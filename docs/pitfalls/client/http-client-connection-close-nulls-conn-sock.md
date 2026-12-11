# With `Connection: close`, `http.client` sets `conn.sock` to `None` after `getresponse()`

Also in: agent

## Symptom
- To give "reading the body" its own timeout (long wait for the first byte, short wait between chunks), `conn.sock.settimeout(x)` was placed **after** `getresponse()` -
  it crashed: `AttributeError: 'NoneType' object has no attribute 'settimeout'` (2026-10-21, on the very first call to the proxy from rusty).
- A subtler variant: `sock = conn.sock; if sock is not None: sock.settimeout(x)` - no crash, but the **read timeout is silently never set** and stays at the header-wait value.
  This repo's Pi relay did exactly that before 2026-10-25 (the read-idle timeout never took effect; it just happened to equal the header timeout); fixed then.

## Root cause
`HTTPConnection.getresponse()` calls `self.close()` when the response `will_close`, setting `self.sock` to None; the body is then read via `resp.fp` (the socket's
makefile). The underlying socket is not really closed; only the `conn.sock` handle is gone.

## Rule
- Right after `conn.connect()`, **keep your own reference** `sock = conn.sock` and call every `settimeout` on it (`client/core.py::_attempt`, `agent/pi/relay.py::Relay._forward`).
- Do not drop `Connection: close` to work around it (the proxy uses one request per connection); do not poke private attributes like `resp.fp.raw._sock`.

## Locks
- Lock: tests/test_client.py::test_non_stream_parses_message_tool_calls_and_usage - mutation `client-conn-sock-after-getresponse` makes it crash
- Lock: tests/test_client.py::test_json_answer_to_a_stream_request_is_parsed_not_crashed
- Lock: tests/test_relay.py::test_read_idle_timeout_applies_after_the_response_head
- Mutation: `relay-sock-from-conn-after-getresponse`

## Source
- agent-dev-harness knowledge card `http-client-connection-close-nulls-conn-sock` (verified 2026-10-21)
- This repo, 2026-10-25: the Pi relay's read-idle timeout never took effect (fixed then)
