import { randomBytes } from "node:crypto";
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { jsx, type UiNode } from "@oh-my-pi/pi-tui";
import { BOARD_HALT, ROOT, ROSTER, STATE } from "./paths";

const HOPS = 16;
const TRIES = 3;
const RETRY_MIN_MS = 30000;
const RETRY_MAX_MS = 30 * 60000;

export const HELPER = join(ROOT, "bin", "omp-bot-helper");

function readJson(path) {
	try {
		return JSON.parse(readFileSync(path, "utf8"));
	} catch {
		return undefined;
	}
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

export function note(dir: string, text: string, hop = 1, user = false) {
	const id = `${String(Date.now()).padStart(13, "0")}-${randomBytes(4).toString("hex")}`;
	const queue = join(dir, "wake");
	mkdirSync(queue, { recursive: true });
	const payload = user ? { id, text, hop, user: true } : { id, text, hop };
	writeFileSync(join(queue, `.${id}`), JSON.stringify(payload));
	renameSync(join(queue, `.${id}`), join(queue, `${id}.json`));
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
				const entry = hold({ id: sent.id, text: sent.text, hop: Number(sent.hop) || 1, user: true });
				rmSync(path, { force: true });
				return entry;
			}
			batch.push({ path, id: sent.id, text: sent.text, hop: Number(sent.hop) || 1 });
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

	pi.on("session_start", async (_event, ctx) => {
		if (ctx.agent?.kind === "sub") return;
		const tick = () => {
			if (existsSync(BOARD_HALT)) return;
			if (!ctx.isIdle() || ctx.hasPendingMessages()) return;
			if (current) {
				if (!ended) return;
				current = undefined;
				ended = false;
				fails = 0;
				retryAt = 0;
				rmSync(held, { force: true });
			}
			if (fails >= TRIES || Date.now() < retryAt) return;
			const entry = next();
			if (!entry) return;
			current = entry;
			ended = false;
			if (entry.user) {
				pi.sendUserMessage(entry.text).catch((error: unknown) => {
					current = undefined;
					rmSync(held, { force: true });
					writeFileSync(join(queue, `${entry.id}.json`), JSON.stringify(entry));
				});
			} else {
				pi.sendMessage(
					{ customType: "self-note", content: words(entry), display: true, attribution: "agent", details: entry },
					{ triggerTurn: true },
				);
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
						`You are the bot ${name}. To ask another bot on the team (${team(name).join(", ") || "nobody else yet"}), use board_post with \`to\` naming them: it wakes them, and their answer arrives as a new turn of yours, so end this one instead of waiting. Use the \`task\` tool for parallel or multi-step delegation (swarms); reserve \`${HELPER} start [--swarm ID [--swarm-size N]] NAME <task>\` (also \`list\`, \`tail NAME\`, \`kill NAME\`, \`clean NAME|--swarm ID\`, \`prune\`, \`reap\`) strictly for long-running background jobs that must survive your own restart (its result arrives as a note to yourself, so end your turn instead of waiting).`,
						...ownPrompt(dir),
					],
				},
	);

	pi.on("agent_end", async (event, ctx) => {
		if (ctx.agent?.kind === "sub") return;
		if (!current) return;
		const final = Array.isArray(event?.messages)
			? event.messages.findLast(message => message?.role === "assistant")
			: undefined;
		const stop = final?.stopReason;
		const failed = stop === "error" || stop === "aborted" || stop === "length";
		if (failed && !event?.willContinue) {
			current = undefined;
			ended = false;
			fails++;
			retryAt = Date.now() + Math.min(RETRY_MAX_MS, RETRY_MIN_MS * 2 ** (fails - 1));
			if (fails >= TRIES) {
				ctx.ui?.notify?.("omp-bot: wake delivery failed 3 times; keeping wake.json held.", "warning");
			}
			return;
		}
		if (!failed) {
			ended = true;
			fails = 0;
			retryAt = 0;
		}
	});
}
