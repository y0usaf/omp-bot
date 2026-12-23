import { randomBytes } from "node:crypto";
import { existsSync, readdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { jsx, type UiNode } from "@oh-my-pi/pi-tui";
import { ROOT, ROSTER, STATE } from "./paths";

export { note } from "./wake-note";
const viaBash = (): boolean => (globalThis as any)[Symbol.for("omp.codemode.tool")] === "bash";

const HOPS = 16;
const LAND_MS = 30000;
const RETRY_MIN_MS = 30000;
const RETRY_MAX_MS = 30 * 60000;
const SAFEGUARD = 0x1200;
const SAFEGUARD_MAX = 3;
const MAX_FAILS = 10;
const SAFEGUARD_RE = /Antigravity safeguard:|user's own new message only/i;

export const HELPER = join(ROOT, "bin", "omp-bot-helper");

function readJson(path) {
	try {
		return JSON.parse(readFileSync(path, "utf8"));
	} catch {
		return undefined;
	}
}

function safeguard(message) {
	const text = typeof message?.errorMessage === "string" ? message.errorMessage : "";
	return (
		message?.stopReason === "error" &&
		((typeof message?.errorId === "number" && (message.errorId & SAFEGUARD) === SAFEGUARD) ||
			SAFEGUARD_RE.test(text))
	);
}

function team(self) {
	const bots = readJson(ROSTER);
	if (!Array.isArray(bots)) return [];
	return bots
		.filter(bot => bot?.name && bot.name !== self)
		.map(bot => (typeof bot.via === "string" && bot.via && bot.via !== self ? `${bot.name} (reached via ${bot.via})` : bot.name));
}

function ownPrompt(dir: string) {
	try {
		const text = readFileSync(join(dir, "prompt.md"), "utf8").trim();
		return text ? [text] : [];
	} catch {
		return [];
	}
}

function finished(branch, entry): boolean {
	const queued = Number.parseInt(String(entry.id ?? ""), 10) || 0;
	let seen = false;
	let failed = false;
	for (const item of branch ?? []) {
		if (item?.type === "custom_message" && item.customType === "self-note") {
			if (entry.id && item.details?.id === entry.id) {
				seen = true;
				failed = false;
			}
			continue;
		}
		const message = item?.type === "message" ? item.message : undefined;
		const blocks = Array.isArray(message?.content) ? message.content : [];
		if (message?.role === "user") {
			const text = typeof message.content === "string" ? message.content : blocks.map(block => block?.text ?? "").join("");
			if (entry.user && queued && (message.timestamp ?? 0) >= queued && text.trim() === entry.text.trim()) {
				seen = true;
				failed = false;
			} else if (failed) seen = false;
		} else if (message?.role === "assistant") {
			failed = ["error", "aborted", "length"].includes(message.stopReason);
			if (seen && message.stopReason === "stop" && !blocks.some(block => block?.type === "toolCall")) return true;
		}
	}
	return false;
}

export default function wake(pi) {
	const name = process.env.OMP_BOT_NAME;
	if (!name) return;
	pi.setLabel("Notes to self");
	const dir = join(STATE, "bots", name);
	const queue = join(dir, "wake");
	const held = join(dir, "wake.json");
	let current;
	let ended = false;
	let landed = true;
	let missedAt = 0;
	let fails = 0;
	let retryAt = 0;

	pi.registerMessageRenderer("self-note", message => {
		const text = String(message?.details?.text ?? "");
		return jsx("card", {
			role: "omp.custom",
			variant: "bare",
			head: [{ t: "Note to self", s: "muted" }],
			children: [jsx("md", { text })],
		}) as UiNode;
	});

	const hold = (entry) => {
		const tmp = `${held}.${randomBytes(4).toString("hex")}`;
		writeFileSync(tmp, JSON.stringify(entry));
		renameSync(tmp, held);
		return entry;
	};

	const drop = (reason: string, entry) => {
		current = undefined;
		ended = false;
		fails = 0;
		retryAt = 0;
		rmSync(held, { force: true });
		pi.logger?.warn?.(`wake: ${reason}`, { id: entry?.id });
	};

	const failEntry = (entry, handoff: boolean, spent = false) => {
		if (handoff) {
			const safeguards = (Number(entry.safeguards) || 0) + 1;
			if (!entry.user) {
				hold({ ...entry, user: true, safeguards });
				current = undefined;
				ended = false;
				fails = 0;
				retryAt = 0;
				return;
			}
			if (safeguards >= SAFEGUARD_MAX) {
				drop("dropping wake after repeated safeguard rejections", entry);
				return;
			}
			hold({ ...entry, safeguards });
			current = undefined;
			ended = false;
			fails = safeguards;
			retryAt = Date.now() + Math.min(RETRY_MAX_MS, RETRY_MIN_MS * 2 ** Math.min(safeguards - 1, 10));
			return;
		}
		const total = Math.max(fails + 1, (Number(entry.fails) || 0) + 1);
		if (total >= MAX_FAILS && !spent) {
			drop("dropping wake after repeated delivery failures", entry);
			return;
		}
		hold({ ...entry, fails: total });
		current = undefined;
		ended = false;
		fails = total;
		retryAt = Date.now() + Math.min(RETRY_MAX_MS, RETRY_MIN_MS * 2 ** Math.min(total - 1, 10));
	};

	const next = () => {
		if (existsSync(held)) {
			const entry = readJson(held);
			if (entry && typeof entry.text === "string") return entry;
			try {
				renameSync(held, `${held}.corrupt`);
			} catch {
				rmSync(held, { force: true });
			}
		}
		const waiting = [];
		try {
			for (const file of readdirSync(queue)) if (file.endsWith(".json")) waiting.push(file);
		} catch {}
		waiting.sort();
		const batch = [];
		for (const file of waiting) {
			const path = join(queue, file);
			const sent = readJson(path);
			if (!sent || typeof sent.text !== "string") {
				rmSync(path, { force: true });
				continue;
			}
			if (sent.user === true) {
				if (batch.length) continue;
				const entry = hold({ id: sent.id, text: sent.text, hop: Number.isFinite(Number(sent.hop)) ? Number(sent.hop) : 1, user: true });
				rmSync(path, { force: true });
				return entry;
			}
			batch.push({ path, id: sent.id, text: sent.text, hop: Number.isFinite(Number(sent.hop)) ? Number(sent.hop) : 1 });
		}
		if (!batch.length) return undefined;
		const merged = hold(
			batch.length === 1
				? { id: batch[0].id, text: batch[0].text, hop: batch[0].hop, user: false }
				: {
						id: batch[batch.length - 1].id,
						text: batch.map(item => item.text).join("\n\n---\n\n"),
						hop: Math.max(...batch.map(item => item.hop)),
						user: false,
						count: batch.length,
					},
		);
		for (const item of batch) rmSync(item.path, { force: true });
		return merged;
	};

	const words = entry =>
		[
			"<self-note>",
			"You sent this to yourself, e.g. from a background job reporting back. No reply goes anywhere; act on it." +
				(entry.hop >= HOPS ? " This chain is at its limit, so you can't note yourself again from here." : ""),
			"",
			entry.text,
			"</self-note>",
		].join("\n");

	const selfNote = entry => ({ customType: "self-note", content: words(entry), display: true, attribution: "agent", details: entry });

	pi.on("message_end", (event, ctx) => {
		if (ctx.agent?.kind !== "sub" && current && event.message?.customType === "self-note" && event.message.details?.id === current.id) landed = true;
	});

	pi.on("session_start", async (_event, ctx) => {
		if (ctx.agent?.kind === "sub") return;
		const branch = () => ctx.sessionManager?.getBranch?.() ?? [];
		const joinTurn = () => {
			if (current || Date.now() < retryAt) return;
			const entry = next();
			if (!entry || entry.user || branch().some(item => item?.type === "custom_message" && item.details?.id === entry.id)) return;
			current = entry;
			ended = false;
			landed = false;
			missedAt = 0;
			pi.sendMessage(selfNote(entry), { deliverAs: "aside" });
		};
		const tick = () => {
			if (!ctx.isIdle()) return joinTurn();
			if (ctx.hasPendingMessages()) return;
			if (current && !landed) {
				missedAt ||= Date.now();
				if (Date.now() - missedAt < LAND_MS) return;
				current = undefined;
				landed = true;
			}
			if (current) {
				if (!ended) return;
				current = undefined;
				ended = false;
				fails = 0;
				retryAt = 0;
				rmSync(held, { force: true });
			}
			if (Date.now() < retryAt) return;
			const entry = next();
			if (!entry) return;
			if (finished(branch(), entry)) {
				rmSync(held, { force: true });
				return;
			}
			current = entry;
			ended = false;
			landed = true;
			if (entry.user) {
				Promise.resolve(pi.sendUserMessage(entry.text)).catch((error: unknown) => {
					if (current !== entry) return;
					const msg = error instanceof Error ? error.message : String(error ?? "");
					failEntry(entry, SAFEGUARD_RE.test(msg));
				});
			} else {
				pi.sendMessage(selfNote(entry), { triggerTurn: true });
			}
		};
		ctx.setTimeout(() => ctx.setInterval(tick, 1000), 5000);
	});

	pi.on("before_agent_start", (event, ctx) =>
		ctx.agent?.kind === "sub"
			? undefined
			: {
					systemPrompt: [
						...event.systemPrompt,
						`You are the bot ${name}. To ask another bot on the team (${team(name).join(", ") || "nobody else yet"}), ${viaBash() ? "run \`board post --topic <topic> --body <text> --to <Name>\`" : "use board_post with \`to\` naming them"}: it wakes them, and their answer arrives as a new turn of yours, so end this one instead of waiting. Use ${viaBash() ? "the \`task\` command" : "the \`task\` tool"} for parallel or multi-step delegation (swarms); reserve \`${HELPER} start [--swarm ID [--swarm-size N]] NAME <task>\` (also \`list\`, \`tail NAME\`, \`kill NAME\`, \`clean NAME|--swarm ID\`, \`reap\`) strictly for long-running background jobs that must survive your own restart (its result arrives as a note to yourself, so end your turn instead of waiting).`,
						"A `done` report names the check you ran and its result. For anything visible it includes a picture of the real window, which you opened and looked at first. If you did not check something, write \"not checked\" and do not call it done.",
						...ownPrompt(dir),
					],
				},
	);

	pi.on("agent_end", async (event, ctx) => {
		if (ctx.agent?.kind === "sub") return;
		if (!current || !landed) return;
		const final = Array.isArray(event?.messages)
			? event.messages.findLast(message => message?.role === "assistant")
			: undefined;
		const stop = final?.stopReason;
		const failed = stop === "error" || stop === "aborted" || stop === "length";
		const continuing = Boolean(event?.willContinue && !event?.awaitingAsyncWork);
		if (continuing) return;
		if (failed) {
			failEntry(current, safeguard(final), /Every account for \S+ is used up\./.test(final.errorMessage ?? ""));
			return;
		}
		current = undefined;
		ended = false;
		fails = 0;
		retryAt = 0;
		rmSync(held, { force: true });
	});
}
