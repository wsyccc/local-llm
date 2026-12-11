/**
 * local_llm Pi guard extension -- forward-only; all criteria live in Python (`local_llm.agent.pi.guard`; design doc docs/design/pi-loop.md).
 *
 * Before each tool call (`tool_call`) and after each tool result (`tool_result`), POST it with its toolCallId to the local relay's guard endpoint
 * and block / replace the result per the verdict. The env protocol exists only on the Python side ("Extension env protocol" in `guard.py`); this file only reads it:
 *   - guard URL LOCAL_LLM_GUARD_URL; verdict timeout LOCAL_LLM_GUARD_TIMEOUT_MS (ms; no numbers duplicated here: unreadable = missing config, always "block");
 *   - the guard token lives in the 0600 file named by LOCAL_LLM_GUARD_TOKEN_FILE (not the same token the relay issues to Pi for model requests): read on load and deleted immediately,
 *     and these keys are removed from process.env -- Pi builds bash's env from process.env live, so bash children get nothing.
 * Every failure fails closed: relay unreachable, non-200, unrecognized verdict, timeout, Pi cancelling the round (ctx.signal) -> block this call / withhold this result
 * (never pass the original result through). When a tool_result handler throws, Pi forwards the original result (pitfall card docs/pitfalls/agent/pi-extension-handler-errors-fail-open.md),
 * so both handlers catch everything themselves. When replacing a result, `details` is cleared too: it holds the unclipped / unscrubbed original and would land in the event stream.
 * Only Node built-ins (fetch / fs); imports no packages (not even types).
 */

import { readFileSync, unlinkSync } from "node:fs";

function takeToken(path: string): string {
	if (!path) {
		return "";
	}
	let tok = "";
	try {
		tok = readFileSync(path, "utf8").trim();
	} catch {
		tok = ""; // unreadable = no token: every verdict request fails, so everything is blocked
	}
	try {
		unlinkSync(path);
	} catch {
		// if it cannot be deleted, Python deletes it at cleanup (the file is 0600, readable only by this user)
	}
	return tok;
}

const GUARD_URL: string = process.env.LOCAL_LLM_GUARD_URL || "";
const GUARD_TOKEN: string = takeToken(process.env.LOCAL_LLM_GUARD_TOKEN_FILE || "");
const GUARD_TIMEOUT_MS: number = Number(process.env.LOCAL_LLM_GUARD_TIMEOUT_MS || "NaN");
for (const k of ["LOCAL_LLM_GUARD_URL", "LOCAL_LLM_GUARD_TOKEN_FILE", "LOCAL_LLM_GUARD_TIMEOUT_MS"]) {
	delete process.env[k];
}

function signalFor(ctx: any): AbortSignal {
	const timeout = AbortSignal.timeout(GUARD_TIMEOUT_MS);
	let s: any = undefined;
	try {
		s = ctx ? ctx.signal : undefined; // Pi's ctx.signal is a getter: throws when the extension runner is inactive
	} catch {
		s = undefined;
	}
	const anyOf = (AbortSignal as any).any; // Node >= 20.3; without it, only the timeout applies
	if (s && typeof s.aborted === "boolean" && typeof anyOf === "function") {
		return anyOf.call(AbortSignal, [timeout, s]);
	}
	return timeout;
}

async function ask(path: string, body: unknown, ctx: any): Promise<any> {
	if (!GUARD_URL || !GUARD_TOKEN || !(GUARD_TIMEOUT_MS > 0)) {
		throw new Error("guard config missing");
	}
	const r = await fetch(GUARD_URL + path, {
		method: "POST",
		headers: { "content-type": "application/json", authorization: "Bearer " + GUARD_TOKEN },
		body: JSON.stringify(body),
		signal: signalFor(ctx),
	});
	if (r.status !== 200) {
		throw new Error("guard HTTP " + r.status);
	}
	return await r.json();
}

function why(e: any): string {
	try {
		return String(e) + (e && e.cause ? " (" + String(e.cause) + ")" : "");
	} catch {
		return "unprintable error"; // throwing inside catch = Pi forwards the original result, so this must not throw either
	}
}

export default function (pi: any) {
	pi.on("tool_call", async (event: any, ctx: any) => {
		try {
			const v = await ask("/tool_call", { tool: event.toolName, input: event.input, id: event.toolCallId }, ctx);
			if (v && v.block === false) {
				return undefined;
			}
			return { block: true, reason: String((v && v.reason) || "local_llm guard gave no reason; this tool call is not executed") };
		} catch (e) {
			return { block: true, reason: "local_llm guard verdict unavailable; this tool call is not executed: " + why(e) };
		}
	});

	pi.on("tool_result", async (event: any, ctx: any) => {
		try {
			const v = await ask(
				"/tool_result",
				{ tool: event.toolName, content: event.content, isError: event.isError, id: event.toolCallId },
				ctx,
			);
			if (!v || !Array.isArray(v.content)) {
				throw new Error("bad guard verdict");
			}
			return v.isError === true ? { content: v.content, details: {}, isError: true } : { content: v.content, details: {} };
		} catch (e) {
			return {
				content: [{ type: "text", text: "[result withheld: local_llm guard verdict unavailable] " + why(e) }],
				details: {},
				isError: true,
			};
		}
	});
}
