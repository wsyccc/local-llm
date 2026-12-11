// pm2 declaration for the local model service on friday (local_llm; design doc docs/design/serve.md "deploy / switch profile / roll back").
// Single source of truth = serve.json in this directory (interpreter, repo location, pm2 app names); this file only derives
// the two resident apps from it (+ an auto-update cron app for the Strata profile). ⛔ Never repeat addresses / ports here.
//   engine: execve's into the engine process (one resident generation model, ~40-50s cold load); code deploys do not restart it
//           (⛔ never attach it to any "restart on every commit" leg).
//   proxy : auth-forwarding + queueing + accounting (pure repo code, ~1s restart); shutdown drain PROXY_DRAIN_S + PROXY_CUT_GRACE_S
//           must be < kill_timeout (locked by tests/test_deploy_files.py).
// Usage (on friday): cd ~/Work/Auto/local_llm && pm2 start deploy/friday/ecosystem.config.js && pm2 save
const path = require("path");
const fs = require("fs");
const os = require("os");
const cfgPath = path.join(__dirname, "serve.json");
const cfg = JSON.parse(fs.readFileSync(cfgPath, "utf8"));
const home = os.homedir();
const expand = (p) => (p === "~" ? home : p.startsWith("~/") ? path.join(home, p.slice(2)) : p);
const repo = expand(cfg.repo_dir);
const cli = path.join(repo, "bin", "local-llm");
// filter_env (pm2 drops env keys of the invoking shell by **substring**, `key.includes(token)`):
//   - LOCAL_LLM_ / QWEN_SERVE_: this repo's own env comes only from the explicit `env:` below (no stale config leaking in from the shell);
//   - SESSION_FILTER_ENV: the Claude session family + the dev harness's dispatch-session markers. Run pm2 once from a Claude session and
//     CLAUDECODE / CLAUDE_CODE_SESSION_ID / messaging tokens / HARNESS_AUTODEV_DISPATCH ... stay frozen on the resident apps forever.
//     Source of truth for the names = src/local_llm/_internal/nodebin.py::SESSION_ENV_TOKENS
//     (locked by tests/test_deploy_files.py: node really evaluates this file and compares); pitfall card docs/pitfalls/deploy/pm2-freezes-the-callers-env-into-the-app.md.
//   ⚠ filter_env only applies to `pm2 start <this file>`: `pm2 restart|reload|startOrReload <this file>` and `--update-env` merge the
//     shell's whole env without this filter; already-frozen keys only go away with `pm2 delete` + `pm2 start` (docs/design/operations.md §1.1).
const SESSION_FILTER_ENV = [
  "CLAUDE_CONFIG_DIR", "CLAUDECODE", "AI_AGENT", "CLAUDE_EFFORT", "CLAUDE_PID", "CLAUDE_CODE",
  "ANTHROPIC_API_KEY", "HARNESS_CLAUDE_API_LEG", "HARNESS_CLAUDE_API_SITE", "HARNESS_CLAUDE_API_SINCE",
  "HARNESS_CLAUDE_API_KEYSHA", "HARNESS_AUTODEV_DISPATCH",
];
const common = {
  script: cli, interpreter: expand(cfg.python), cwd: repo, autorestart: true, restart_delay: 5000,
  kill_timeout: 30000, env: { LOCAL_LLM_DEPLOY: cfgPath },
  filter_env: ["LOCAL_LLM_", "QWEN_SERVE_"].concat(SESSION_FILTER_ENV),
};
//   update: only when the resident engine is Strata (serve.json has a strata block): runs one `serve engine-update --apply` tick per
//           strata.update_cron (check for a new version -> minor versions auto-upgrade while the engine is idle + health check + roll back
//           on failure -> DM the owner; major versions only ask). autorestart:false = run once and exit until the next cron.
//           ⚠ pm2 also runs a cron app once at `pm2 start` time (it likewise waits for an idle engine). Design doc docs/design/operations.md §11.
const apps = [
  Object.assign({}, common, { name: cfg.pm2.engine_app, args: ["serve", "engine", "--config", cfgPath] }),
  Object.assign({}, common, { name: cfg.pm2.proxy_app, args: ["serve", "proxy", "--config", cfgPath] }),
];
if (cfg.strata) {
  apps.push(Object.assign({}, common, {
    name: cfg.pm2.engine_app + "-update", args: ["serve", "engine-update", "--config", cfgPath, "--apply", "--json"],
    autorestart: false, cron_restart: cfg.strata.update_cron,
  }));
}
module.exports = { apps };
