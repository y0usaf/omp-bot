import { closeSync, existsSync, mkdirSync, openSync, readFileSync, readdirSync, readSync, rmSync, statSync, writeFileSync } from "node:fs";
import { basename, dirname, join } from "node:path";
import { BOARD_HALT, STATE } from "./paths.ts";

const BOT = join(STATE, "bots", process.env.OMP_BOT_NAME ?? "-");
const DIR = join(BOT, "helpers");
const TAIL = 65536;
const KEEP = 24 * 60 * 60 * 1000;
const OUTPUT = 6000;

const key = (parent, id) => `${basename(parent, ".jsonl")}.${String(id).replace(/[^A-Za-z0-9._-]/g, "_")}`;

function lines(file) {
	try {
		const size = statSync(file).size;
		const length = Math.min(size, TAIL);
		const buffer = Buffer.allocUnsafe(length);
		const fd = openSync(file, "r");
		try {
			readSync(fd, buffer, 0, length, size - length);
		} finally {
			closeSync(fd);
		}
		const out = buffer.toString("utf8").split("\n");
		if (length < size) out.shift();
		return out;
	} catch {
		return [];
	}
}

function entryTime(entry) {
	const message = entry?.message;
	if (typeof message?.completedAt === "number" && Number.isFinite(message.completedAt)) return message.completedAt;
	if (typeof message?.timestamp === "number" && Number.isFinite(message.timestamp)) return message.timestamp;
	if (typeof entry?.timestamp === "string") {
		const parsed = Date.parse(entry.timestamp);
		if (Number.isFinite(parsed)) return parsed;
	}
	return 0;
}

function lastMessage(file) {
	for (const line of lines(file).reverse()) {
		let entry;
		try {
			entry = JSON.parse(line);
		} catch {
			continue;
		}
		if (entry?.type !== "message") continue;
		const message = entry.message;
		const text = Array.isArray(message?.content)
			? message.content
					.filter(part => part?.type === "text")
					.map(part => part.text)
					.join("")
					.trim()
			: "";
		return { role: message?.role, stop: message?.stopReason, text, at: entryTime(entry) };
	}
	return undefined;
}

function lastAnsweredAt(session) {
	const rows = session.split("\n");
	for (let i = rows.length - 1; i >= 0; i--) {
		const line = rows[i];
		if (!line) continue;
		let entry;
		try {
			entry = JSON.parse(line);
		} catch {
			continue;
		}
		if (entry?.type !== "message" || entry.message?.role !== "assistant") continue;
		const stop = entry.message.stopReason;
		if (stop === "aborted" || stop === "error") continue;
		const at = entryTime(entry);
		if (at > 0) return at;
	}
	return 0;
}

function handled(session, id) {
	const at = session.lastIndexOf(`task-result id=\\"${id}\\"`);
	if (at < 0) return false;
	const end = session.indexOf("\n", at);
	if (end < 0) return false;
	for (const line of session.slice(end + 1).split("\n")) {
		if (!line) continue;
		let entry;
		try {
			entry = JSON.parse(line);
		} catch {
			return false;
		}
		if (entry?.type !== "message" || entry.message?.role !== "assistant") continue;
		const stop = entry.message.stopReason;
		if (stop === "aborted" || stop === "error") continue;
		return true;
	}
	return false;
}

export default function supervise(pi) {
	if (!process.env.OMP_BOT_NAME) return;
	let ctx;
	let recovered = false;

	pi.setLabel("Bot helpers");

	const register = c => {
		if (c.agent?.kind !== "sub" || (c.agent.depth ?? 0) > 1) return;
		const transcript = c.sessionManager?.getSessionFile?.();
		if (!transcript) return;
		const parent = `${dirname(transcript)}.jsonl`;
		if (!existsSync(parent)) return;
		mkdirSync(DIR, { recursive: true });
		writeFileSync(
			join(DIR, `${key(parent, c.agent.id)}.json`),
			JSON.stringify({ id: c.agent.id, agent: c.agent.name, transcript, parent, since: Date.now() }),
		);
	};

	const recover = c => {
		if (existsSync(BOARD_HALT)) return;
		if (recovered) return;
		const session = c.sessionManager?.getSessionFile?.();
		if (!session) return;
		recovered = true;
		let files;
		try {
			files = readdirSync(DIR);
		} catch {
			return;
		}
		let transcript = "";
		let answeredAt = -1;
		const found = [];
		for (const name of files) {
			if (!name.endsWith(".json")) continue;
			const file = join(DIR, name);
			let entry;
			try {
				entry = JSON.parse(readFileSync(file, "utf8"));
			} catch {
				rmSync(file, { force: true });
				continue;
			}
			if (!entry?.id || !entry?.transcript) {
				rmSync(file, { force: true });
				continue;
			}
			if (Date.now() - (entry.since ?? 0) > KEEP || !existsSync(entry.transcript)) {
				rmSync(file, { force: true });
				continue;
			}
			if (entry.parent !== session) continue;
			const words = lastMessage(entry.transcript);
			if (!words || words.role !== "assistant" || !words.text) continue;
			if (words.stop === "aborted" || words.stop === "error") continue;
			if (!transcript) {
				try {
					transcript = readFileSync(session, "utf8");
				} catch {
					return;
				}
				answeredAt = lastAnsweredAt(transcript);
			}
			if (handled(transcript, entry.id) || (answeredAt > 0 && words.at > 0 && words.at <= answeredAt)) {
				rmSync(file, { force: true });
				continue;
			}
			found.push({ ...entry, file, text: words.text });
		}
		if (found.length === 0) return;
		const provider = c.model?.provider;
		const verbatim = Boolean(
			typeof provider === "string" &&
			(globalThis as { ompVerbatimProviders?: ReadonlySet<string> }).ompVerbatimProviders?.has(provider),
		);
		const blocks = found.map(entry => {
			const text =
				entry.text.length > OUTPUT ? `${entry.text.slice(0, OUTPUT)}\n…(cut; the rest is in ${entry.transcript})` : entry.text;
			return `<task-result id="${entry.id}" agent="${entry.agent}" status="completed" recovered="restart">\n<output>\n${text}\n</output>\n</task-result>`;
		});
		pi.sendMessage(
			{
				customType: "helper-result",
				content: `<system-notice>\n${found.length === 1 ? "A background job finished" : `${found.length} background jobs finished`} before this session restarted, and ${found.length === 1 ? "its result never reached you" : "their results never reached you"}. Resume your work using ${found.length === 1 ? "it" : "them"} below.\n${blocks.join("\n")}\n</system-notice>`,
				display: false,
				attribution: "agent",
			},
			{ deliverAs: "followUp", triggerTurn: !verbatim },
		);
		if (verbatim) {
			for (const entry of found) rmSync(entry.file, { force: true });
		}
	};

	pi.on("session_start", async (_event, c) => {
		ctx = c;
		if (c.agent?.kind === "sub") {
			register(c);
			return;
		}
		c.setTimeout(() => {
			try {
				recover(c);
			} catch (error) {
				ctx?.ui?.notify?.(`omp-bot: couldn't recover helper results: ${error?.message ?? error}`, "warning");
			}
		}, 1500);
	});
}
