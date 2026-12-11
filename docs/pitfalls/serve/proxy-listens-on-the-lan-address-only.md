# The proxy listens on the LAN address only: even on the host itself, connect to `<lan_addr>`; `127.0.0.1:<proxy port>` is refused

Also in: deploy, client

## Symptom (measured 2026-10-25)
A caller on friday itself connected to `127.0.0.1:18080` out of the "local means loopback" habit -> connection refused; `10.0.0.9:18080` worked.

## Root cause
The proxy binds only the `lan_addr` from the deploy config (`src/local_llm/serve/proxy.py::main`) - never 0.0.0.0 and no extra loopback bind;
loopback carries only the **engine** (`serve/config.py::ENGINE_HOST`, for the proxy only, unreachable from the LAN).

## Rule
- Every caller (including the host itself) uses the addresses derived from the deploy config: `Deploy.base_url()` / `health_url()` / `capabilities_url()` / `embed_url()` (all `lan_addr`).
- The host's own `lan_addr` must be in `allowed_peers` (local connections via the LAN address are allowlisted by source IP); if missing, `deploycfg.problems` reports DRIFT.
- On macOS, connecting to your own LAN address goes over lo0 - the first pf rule passes lo0 (pitfall `macos-pf-anchor-allowlist-facts.md`).
- Caller integration notes: `docs/integration/gideon.md`.

## Locks
- Lock: tests/test_pitfalls_serve.py::test_proxy_binds_only_the_lan_address_and_advertises_it
- Lock: tests/test_deploycfg.py::test_problems_flags_a_host_address_missing_from_the_whitelist
- Mutation: `proxy-binds-loopback`

## Source
- Measured 2026-10-25; agent-dev-harness `docs/design/qwen-serve.md` §2.1 ("server / rusty / friday itself all use this one address")
