# A machine outside the allowlist gets its packets silently dropped by pf and waits tens of seconds (not a 403) - decide the route by **machine name** before sending

Also in: deploy

## Symptom
- 2026-10-21, a call from the MacBook: `failure=unreachable`, 4 attempts each with a 3 s connect timeout + backoff, falling back to another model only after 35.9 s.
  Once the pf allowlist was live, packets from outside it were dropped by pf on the host; the proxy never saw them and could not answer 403. The client treated
  `unreachable` as a transient failure and backed off as usual - even though the cause was static configuration.
- Two detours taken: (1) deciding by **source address** (UDP connect to get the source IP, compare with the allowlist) - the requirement was per machine, and the
  laptop's address is not fixed; (2) adding the laptop to the allowlist by mDNS **host name** - pfctl resolves host names at load time, an unresolvable name
  stops the whole rule set from loading, and away from home it resolves to an outside address.

## Root cause
To the client a dropped packet looks the same as "temporarily unreachable"; the only way to avoid waiting is to know "I am not on the list" before sending.

## Rule
- Verdict `src/local_llm/client/reach.py::plan`: by the local **machine name** (tables supplied by the caller: direct list + forwarding table) -> direct / on-demand
  `ssh -L` through a forwarding host / `blocked`. `blocked` -> `not_allowlisted`: no request, no key fetch, no backoff. Machine name unreadable -> connect directly as
  usual (cannot judge != judged no). An explicit address from the caller = no machine check.
- The forward is started **for this one call** and closed afterwards, leaving nothing resident even if the caller is SIGKILLed (`reach.forward_argv`: the remote
  `cat` reads stdin, local stdin is a pipe; `ControlMaster=no` / `ControlPath=none`; `ExitOnForwardFailure=yes`, and if the port is taken, retry once on another port).
- The deploy config allowlist accepts IP addresses only (`src/local_llm/serve/deploycfg.py::parse`, since 2026-10-25; host name -> `ConfigError`).

## Locks
- Lock: tests/test_reach.py::test_plan_routes_by_declared_machine_name_not_by_address
- Lock: tests/test_reach.py::test_client_blocked_route_is_not_allowlisted_without_fetching_a_key
- Lock: tests/test_reach.py::test_forward_argv_cannot_outlive_its_caller
- Lock: tests/test_reach.py::test_a_caller_killed_mid_call_leaves_no_tunnel_behind
- Lock: tests/test_deploycfg.py::test_allowlist_takes_ip_addresses_not_host_names
- Mutation: `reach-unknown-machine-goes-direct`, `deploycfg-accepts-host-names`

## Source
- agent-dev-harness knowledge card `qwen-allowlist-is-a-pf-drop-precheck-source-ip` (verified 2026-10-22)
- agent-dev-harness `docs/design/localllm.md` §3.4 / §8
