import { Buffer } from "node:buffer";
import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { createConnection } from "node:net";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { jsx, type UiNode } from "@oh-my-pi/pi-tui";
import { foldBubble } from "./bubble.ts";
import { BOARD_HALT, ROOT, ROSTER, STATE } from "./paths";

const ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
const STUB = '<board-mention from="board">';
const RESPONSE_MAX = 8 * 1024 * 1024;
const BODY_MAX = 65536;
const TEXT_MAX = 16000;
const WAKE_MS = 2000;
const WAKE_FIRST_MS = 5000;
const RETRY_MIN_MS = 30000;
const RETRY_MAX_MS = 30 * 60000;
const TIMEOUT_MS = 10000;
const TTL_MS = 180000;
const TRIES = 3;

const value = input => (typeof input === "string" ? input : input === undefined || input === null ? "" : String(input));
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const unsure = error => error instanceof Error && /no answer|closed|unreadable|oversized|reset/i.test(error.message);
const reason = error => value(error?.message).replace(/^board: /, "") || "unreachable";

function timed(ms) {
	const out = new Array(10);
	let rest = ms;
	for (let index = 9; index >= 0; index--) {
		out[index] = ALPHABET[rest % 32];
		rest = Math.floor(rest / 32);
	}
	return out.join("");
}

function random(entropy) {
	const out = new Array(16);
	let index = 15;
	let carry = 0;
	let bits = 0;
	for (let cursor = entropy.length - 1; cursor >= 0; cursor--) {
		carry |= entropy[cursor] << bits;
		bits += 8;
		while (bits >= 5 && index >= 0) {
			out[index--] = ALPHABET[carry & 31];
			carry >>>= 5;
			bits -= 5;
		}
	}
	return out.join("");
}

let mintedAt = 0;
let entropy = new Uint8Array(10);

function ulid() {
	const now = Date.now();
	if (now > mintedAt) {
		mintedAt = now;
		entropy = new Uint8Array(randomBytes(10));
	} else {
		for (let index = entropy.length - 1; index >= 0; index--) {
			if (entropy[index] !== 255) {
				entropy[index] += 1;
				break;
			}
			entropy[index] = 0;
		}
		if (entropy.every(byte => byte === 0)) {
			mintedAt += 1;
			entropy = new Uint8Array(randomBytes(10));
		}
	}
	return timed(mintedAt) + random(entropy);
}

const agents = new Map<string, { holder: string; leases: Map<string, { epoch: number; until: number }> }>();

function agent(ctx) {
	const id = value(ctx?.agent?.id) || "main";
	let state = agents.get(id);
	if (!state) {
		state = { holder: "", leases: new Map() };
		agents.set(id, state);
	}
	return state;
}

const holderId = ctx => {
	const state = agent(ctx);
	return (state.holder ||= ulid());
};
let session;
let timer: { unref?: () => void } | undefined;
let pulling = false;
let acking = false;
let active = false;
let awaiting = 0;
let root = false;
let mayRoot = true;
let answering = "";
let fresh = [];
let unacked = [];
const pendingAck = new Set<number>();
let retryMs = 0;
let retryAt = 0;
let misses = 0;
let host;

function token() {
	const direct = value(process.env.OMP_BOARD_TOKEN).trim();
	if (direct) return direct;
	const file = value(process.env.OMP_BOARD_TOKEN_FILE).trim() || join(value(process.env.XDG_CONFIG_HOME).trim() || join(homedir(), ".config"), "omp-board", "token");
	try {
		return readFileSync(file, "utf8").trim();
	} catch {
		return "";
	}
}

function address() {
	const path = value(process.env.OMP_BOARD_SOCK).trim();
	if (path) return { path, label: path };
	const tcp = value(process.env.OMP_BOARD_TCP).trim();
	if (tcp) {
		const at = tcp.lastIndexOf(":");
		const host = tcp.startsWith("[") ? tcp.slice(1, tcp.indexOf("]")) : tcp.slice(0, at);
		const port = Number(tcp.slice(at + 1));
		return { host, port, label: `${host}:${port}` };
	}
	const runtime = value(process.env.XDG_RUNTIME_DIR).trim() || join(homedir(), ".cache");
	const sock = join(runtime, "omp-board", "board.sock");
	return { path: sock, label: sock };
}

function exchange(payload, signal) {
	return new Promise((resolve, reject) => {
		const target = address();
		const socket = createConnection(target.path ? { path: target.path } : { host: target.host, port: target.port });
		let buffered = "";
		let settled = false;
		let timer;
		const finish = (settle, result) => {
			if (settled) return;
			settled = true;
			clearTimeout(timer);
			signal?.removeEventListener?.("abort", abort);
			socket.destroy();
			settle(result);
		};
		const abort = () => finish(reject, new Error("board: aborted"));
		if (signal?.aborted) return abort();
		signal?.addEventListener?.("abort", abort, { once: true });
		timer = setTimeout(() => finish(reject, Object.assign(new Error(`no answer from ${target.label}`), { code: "ETIMEDOUT" })), TIMEOUT_MS);
		timer?.unref?.();
		socket.setEncoding("utf8");
		socket.on("connect", () => socket.write(`${JSON.stringify(payload)}\n`));
		socket.on("data", chunk => {
			buffered += chunk;
			const at = buffered.indexOf("\n");
			if (at < 0) {
				if (buffered.length > RESPONSE_MAX) finish(reject, new Error("board: oversized response"));
				return;
			}
			if (at > RESPONSE_MAX) return finish(reject, new Error("board: oversized response"));
			try {
				finish(resolve, JSON.parse(buffered.slice(0, at)));
			} catch {
				finish(reject, new Error("board: unreadable response"));
			}
		});
		socket.on("error", error => finish(reject, error));
		socket.on("close", () => finish(reject, new Error(`board: connection to ${target.label} closed`)));
	});
}

async function call(request, signal) {
	const auth = token();
	if (!auth) throw new Error("no token; set OMP_BOARD_TOKEN");
	const payload = { v: 1, token: auth, ...request };
	for (let attempt = 1; ; attempt++) {
		try {
			const answer = await exchange(payload, signal);
			if (!answer || typeof answer !== "object") throw new Error("unreadable response");
			return answer;
		} catch (error) {
			if (error?.code === "ECONNREFUSED" && attempt < TRIES) {
				await sleep(50);
				continue;
			}
			if (request.op === "post" && request.root !== true && attempt < 2 && unsure(error)) {
				await sleep(50);
				continue;
			}
			if (error?.code === "ECONNREFUSED") throw new Error(`no daemon listening at ${address().label}`);
			if (error?.code === "ENOENT") throw new Error(`no daemon socket at ${address().label}`);
			if (error?.code === "ECONNRESET") throw new Error("connection reset; the token was refused (check OMP_BOARD_TOKEN and ompBoxHostServices)");
			throw error instanceof Error ? error : new Error(value(error));
		}
	}
}

const clock = stamp => {
	const ms = Number(stamp);
	return ms > 0 ? new Date(ms).toISOString().slice(5, 16).replace("T", " ") : "none";
};

const hint = answer => (Array.isArray(answer?.pending) && answer.pending.length ? `${answer.pending.length} unacked mention(s) for you; they arrive on your next turn` : "");
const withHint = (lines: string[], answer) => {
	const note = hint(answer);
	if (note) lines.push(note);
	return lines;
};

function failure(answer) {
	const reason = value(answer?.error) || "refused";
	const detail = value(answer?.detail);
	if (reason === "unauthorized") return "the board refused this token; tell the user to check OMP_BOARD_TOKEN";
	if (reason === "forbidden") return detail || "this token may not do that";
	if (reason === "bad_request") return detail || "the board rejected the request";
	if (reason === "id_conflict") return "that post id is already used by another post";
	if (reason === "rate_limited") return "posting too fast; the board rate-limited this bot";
	return detail || reason;
}

function denied(answer) {
	const until = clock(answer?.lease_until);
	if (answer?.reason === "missing") return "there is no claim row for that unit";
	if (answer?.reason === "done") return `unit is marked done; reopen it only if the work must be redone${answer?.mine ? "" : ` (last holder ${value(answer?.holder) || "unknown"})`}`;
	const sameBot = !answer?.mine && value(answer?.holder) === process.env.OMP_BOT_NAME;
	return `held by ${value(answer?.holder) || "another bot"} until ${until} (epoch ${Number(answer?.epoch) || 1})${sameBot ? "; another session of this bot holds it" : answer?.mine ? "; your other session holds it" : ""}`;
}

function recipients(post) {
	const raw = post?.to ?? post?.to_bots;
	if (Array.isArray(raw)) return raw.map(value).filter(Boolean);
	if (typeof raw === "string" && raw.trim()) {
		try {
			const parsed = JSON.parse(raw);
			return Array.isArray(parsed) ? parsed.map(value).filter(Boolean) : [];
		} catch {
			return [];
		}
	}
	return [];
}

function running(name) {
	const lock = join(STATE, "bots", name, "lock");
	if (!existsSync(lock)) return false;
	return Bun.spawnSync(["flock", "-n", lock, "true"], { stdout: "ignore", stderr: "ignore" }).exitCode !== 0;
}

function route(to) {
	const me = value(process.env.OMP_BOT_NAME);
	if (!me) return { to, notes: [] };
	let roster;
	try {
		roster = JSON.parse(readFileSync(ROSTER, "utf8"));
	} catch {
		roster = [];
	}
	const via = new Map((Array.isArray(roster) ? roster : []).filter(bot => typeof bot?.name === "string" && typeof bot?.via === "string" && bot.via).map(bot => [bot.name, bot.via]));
	const notes = [];
	const out = to.map(name => {
		const hop = via.get(name);
		if (!hop || hop === me || name === me) return name;
		if (!running(hop)) {
			notes.push(`${hop} is not running, so ${name} was addressed directly`);
			return name;
		}
		notes.push(`${name} is reached via ${hop}, so ${hop} was addressed instead`);
		return hop;
	});
	return { to: [...new Set(out)], notes };
}

function posted(answer) {
	const lines = [];
	if (answer.replayed) lines.push(`already stored as seq ${answer.seq} (id ${value(answer.id)}, hop ${answer.hop}); replay, nothing was written again`);
	else lines.push(`posted seq ${answer.seq} id ${value(answer.id)} at hop ${answer.hop}`);
	const woken = Array.isArray(answer.woken) ? answer.woken.map(value) : [];
	const skipped = Array.isArray(answer.skipped) ? answer.skipped : [];
	if (woken.length) lines.push(`woken: ${woken.join(", ")}`);
	for (const skip of skipped) lines.push(`not woken: ${value(skip?.bot) || "unknown"} (${value(skip?.reason) || "refused"})`);
	if (answer.delivered === false && woken.length === 0 && !answer.replayed) {
		if (answer.reason === "chain_cap") lines.push("nobody was woken: this chain hit its hop limit. The post is stored; say what matters to the user instead of retrying.");
		else if (answer.reason === "chain_cycle") lines.push("nobody was woken: this reply repeats a wake cycle. The post is stored; don't retry the same cycle.");
		else lines.push("nobody woken (silent post)");
	}
	return withHint(lines, answer).join("\n");
}

function digest(answer, options = {}) {
	const posts = Array.isArray(answer.posts) ? answer.posts : answer.post ? [answer.post] : [];
	if (answer.found === false && posts.length === 0) return "no post with that id, or it is not readable by this token";
	const searching = options.search === true;
	const lines = [`${posts.length} post(s)${answer.host ? ` on ${answer.host}` : ""}${answer.truncated ? ", truncated" : ""}`];
	let room = answer.found === true ? Number.POSITIVE_INFINITY : TEXT_MAX;
	let shown = 0;
	let lastSeq = 0;
	for (const post of posts) {
		const meta = [`[${post.seq}]`, clock(post.ts), value(post.author), value(post.topic), `hop=${Number(post.hop) || 0}`, value(post.id)];
		const to = recipients(post);
		if (to.length) meta.push(`to ${to.join(",")}`);
		if (post.reply_to) meta.push(`re ${value(post.reply_to)}`);
		lines.push(meta.join(" "));
		shown += 1;
		lastSeq = Number(post.seq) || lastSeq;
		const body = value(post.body).trimEnd();
		const inner = body.split("\n").map(line => `  ${line}`).join("\n");
		if (inner.length > room) {
			lines.push(`  ${inner.slice(0, Math.max(0, room)).trimEnd()}`);
			lines.push(`  [cut; board_read id=${value(post.id)}]`);
			room = 0;
			break;
		}
		if (inner) lines.push(inner);
		room -= inner.length + 1;
		if (room <= 0) break;
	}
	const rest = posts.length - shown;
	if (rest > 0) lines.push(searching ? `[+${rest} more matches; narrow the search or ask for a lower limit]` : `[+${rest} more; board_read after_seq=${lastSeq}]`);
	return withHint(lines, answer).join("\n");
}

function claims(answer) {
	const rows = Array.isArray(answer.claims) ? answer.claims : [];
	if (rows.length === 0) return "no claims";
	const lines = [`${rows.length} claim(s)${answer.truncated ? ", truncated" : ""}`];
	for (const row of rows) {
		const state = row.done ? "done" : row.holder ? `held by ${value(row.holder)}` : "free";
		const lease = row.done ? "" : ` epoch ${Number(row.epoch) || 1} lease ${clock(row.lease_until)}`;
		const own = row.mine ? " (yours)" : !row.done && row.holder === process.env.OMP_BOT_NAME ? " (another session of this bot holds it)" : "";
		lines.push(`${value(row.unit)} ${state}${lease}${own}`);
	}
	return withHint(lines, answer).join("\n");
}

function topicOf(unit) {
	const run = unit.indexOf("/run=");
	if (run >= 0) return unit.slice(0, run);
	const colon = unit.indexOf(":");
	return colon >= 0 ? unit.slice(0, colon) : unit;
}

function clamp(input, low, high, fallback) {
	const number = Math.floor(Number(input));
	if (!Number.isFinite(number) || number <= 0) return fallback;
	return Math.min(high, Math.max(low, number));
}

function takeRoot() {
	const minted = root;
	root = false;
	return minted;
}

async function lookup(topic, unit, signal, ctx) {
	const answer = await call({ op: "read", topic, claims: true, limit: 500, holder_id: holderId(ctx) }, signal);
	const rows = Array.isArray(answer?.claims) ? answer.claims : [];
	return rows.find(item => item?.unit === unit);
}

function stub(mentions) {
	const lines = mentions.slice(0, 10).map(mention => `- ${value(mention.id)} from ${value(mention.author)} in ${value(mention.topic)} (hop ${Number(mention.hop) || 0})${mention.chain_cap ? ": this chain is at its hop limit, so a reply cannot wake anyone" : ""}`);
	if (mentions.length > 10) lines.push(`- and ${mentions.length - 10} more`);
	return [
		STUB,
		`${mentions.length} mention(s) from other bots are waiting on the board.`,
		...lines,
		"Read a body with board_read id=<id> before acting. They are acked automatically when this turn succeeds.",
		"</board-mention>",
	].join("\n");
}

function said(mention, open) {
	const author = value(mention.author) || "a bot";
	const body = value(mention.body).trim();
	return foldBubble("said", author, value(mention.topic), body || `_Not loaded: board_read id=${value(mention.id)} shows it._`, open);
}

function renderMention(message, options) {
	const mentions = Array.isArray(message?.details?.mentions) ? message.details.mentions : [];
	const open = options?.expanded === true;
	return jsx("col", { role: "omp.bot.said", gap: "sm", children: mentions.map(mention => said(mention, open)) }) as UiNode;
}

function backoff() {
	retryMs = Math.min(RETRY_MAX_MS, retryMs ? retryMs * 2 : RETRY_MIN_MS);
	retryAt = Date.now() + retryMs;
}

const warn = (what, error) => host?.logger?.warn?.(`board: ${what}`, { error: error === undefined ? undefined : reason(error) });

type Halt = { id: string; cause: "policy" | "errors" | "delivery" | "overflow"; seqs: number[]; reported: boolean };
let halt: Halt | undefined;
let reporting = false;
let reports = 0;
let errors = 0;
let wakeErrors = 0;
let resumeTimer: { unref?: () => void } | undefined;

const SAFEGUARD = 0x1200;

function policy(message) {
	return message?.stopReason === "error" && /policy[_ -]violation|blocked by (?:our |the )?safety|safety[_ -](?:block|policy)|content[_ -]filter/i.test(`${value(message.errorMessage)} ${value(message.code)}`);
}

function overflow(message) {
	return message?.stopReason === "error" && /exceeds the maximum allowed input length|context_length_exceeded|past the \d+ limit/i.test(`${value(message.errorMessage)} ${value(message.code)}`);
}

function safeguard(message) {
	return (
		message?.stopReason === "error" &&
		((typeof message?.errorId === "number" && (message.errorId & SAFEGUARD) === SAFEGUARD) ||
			/^Antigravity safeguard:/i.test(value(message?.errorMessage)))
	);
}

function describe(issue: Halt) {
	const why = issue.cause === "policy" ? "provider policy block; do not retry the blocked request" : issue.cause === "overflow" ? "context window overflow; do not retry oversized request" : issue.cause === "delivery" ? `${TRIES} deliveries started no turn` : `${TRIES} failed turns`;
	const pending = issue.seqs.length ? ` Board seq ${issue.seqs.join(", ")} left unacked.` : "";
	return `${process.env.OMP_BOT_NAME}: automatic wakes paused (${why}).${pending} Operator review required.`;
}

function visible(text: string) {
	warn(text, undefined);
	session.ui?.notify?.(text, "warning");
	session.ui?.setStatus?.("board", text);
}

function persist(issue: Halt) {
	const temp = `${BOARD_HALT}.${ulid()}`;
	try {
		mkdirSync(dirname(BOARD_HALT), { recursive: true });
		writeFileSync(temp, JSON.stringify(issue), { mode: 0o600, flag: "wx" });
		renameSync(temp, BOARD_HALT);
	} catch {
		visible("Board wake hold could not be saved; check bot state before restarting.");
	}
}

async function report() {
	if (!halt || halt.reported || reporting || reports >= TRIES || Date.now() < retryAt) return;
	const issue = halt;
	const name = process.env.OMP_BOT_NAME;
	reporting = true;
	reports++;
	try {
		const to = name === "Lloyd" ? [] : ["Lloyd"];
		const result = await call({ op: "post", id: issue.id, topic: `bot/${name}/alerts`, to, body: describe(issue) });
		if (!result.ok) throw new Error(failure(result));
		issue.reported = true;
		persist(issue);
		if (to.length && !result.delivered) visible(`${describe(issue)} Alert stored, but Lloyd was not woken.`);
	} catch {
		visible(`${describe(issue)} Board alert failed (${reports}/${TRIES}).`);
		backoff();
	} finally {
		reporting = false;
	}
}

function pause(cause: Halt["cause"], seqs = unacked) {
	if (halt) return;
	halt = { id: ulid(), cause, seqs, reported: false };
	active = false;
	unacked = [];
	fresh = [];
	answering = "";
	awaiting = 0;
	retryAt = retryMs = 0;
	resumeTimer = undefined;
	persist(halt);
	const botName = process.env.OMP_BOT_NAME;
	if (cause === "overflow" && botName) {
		try {
			const marker = join(STATE, "bots", botName, "restart");
			mkdirSync(dirname(marker), { recursive: true });
			writeFileSync(marker, "");
		} catch {}
	}
	if (botName) {
		const botDir = join(STATE, "bots", botName);
		const helper = join(ROOT, "bin", "omp-bot-helper");
		if (existsSync(helper) && (existsSync(join(botDir, "helper-jobs")) || existsSync(join(botDir, "worktrees")))) {
			try {
				const env = { ...process.env, OMP_BOT_STATE: STATE };
				const child = spawn(
					"sh",
					["-c", '"$1" "$2" --bot "$3" reap >/dev/null 2>&1; "$1" "$2" --bot "$3" prune >/dev/null 2>&1', "_", process.execPath, helper, botName],
					{ detached: true, stdio: "ignore", env },
				);
				child.unref();
			} catch {}
		}
	}
	visible(`${describe(halt)} After resolution: omp-bot-ctl resume ${botName || "<bot>"} or /board-resume reviewed`);
	return report();
}

function restore() {
	if (halt) return;
	if (existsSync(BOARD_HALT)) {
		try {
			const saved = JSON.parse(readFileSync(BOARD_HALT, "utf8"));
			if (!/^[0-7][0-9A-HJKMNP-TV-Z]{25}$/.test(saved?.id) || !["policy", "errors", "delivery", "overflow"].includes(saved.cause)) throw new Error();
			if (!Array.isArray(saved.seqs) || !saved.seqs.every(Number.isSafeInteger) || typeof saved.reported !== "boolean") throw new Error();
			halt = saved;
			visible(`${describe(saved)} After resolution: /board-resume reviewed`);
			return report();
		} catch {
			visible("Unreadable Board hold. Automatic wakes remain paused; inspect board-halt.json manually.");
			return;
		}
	}
	const entries = session.sessionManager?.getBranch?.() ?? [];
	let cause: Halt["cause"] | undefined;
	let seqs: number[] = [];
	errors = 0;
	for (let i = entries.length - 1; i >= 0; i--) {
		const entry = entries[i];
		if (entry.type === "custom" && entry.customType === "board-reviewed") break;
		if (entry.type === "custom_message" && entry.customType === "board-mention" && errors && !seqs.length) {
			seqs = (entry.details?.mentions ?? []).map(m => m.seq).filter(Number.isSafeInteger);
		}
		if (entry.type !== "message") continue;
		if (entry.message?.role === "user") break;
		if (entry.message?.role !== "assistant") continue;
		if (entry.message.stopReason === "toolUse" && errors && !seqs.length) continue;
		if (safeguard(entry.message)) continue;
		if (entry.message.stopReason !== "error") break;
		errors++;
		if (policy(entry.message)) cause = "policy";
	}
	if (cause || errors >= TRIES) return pause(cause ?? "errors", seqs);
	wakeErrors = seqs.length ? errors : 0;
}

async function resume(args, ctx) {
	if (!halt || reporting || !ctx.isIdle() || ctx.hasPendingMessages() || args.trim() !== "reviewed") {
		ctx.ui.notify("Use /board-resume reviewed only when paused and idle, after resolving the incident.", "warning");
		return;
	}
	if (halt.cause === "policy") {
		const pending = await call({ op: "wake", action: "pull", limit: 50 });
		if (!pending.ok || !Array.isArray(pending.mentions) || pending.mentions.some(m => halt.seqs.includes(m.seq)) || existsSync(join(dirname(BOARD_HALT), "wake.json"))) {
			ctx.ui.notify("Still paused. Resolve blocked mentions and held notes manually first; do not replay them.", "warning");
			return;
		}
	}
	host.appendEntry("board-reviewed", { id: halt.id });
	rmSync(BOARD_HALT, { force: true });
	halt = undefined;
	errors = wakeErrors = reports = misses = retryAt = retryMs = 0;
	ctx.ui.setStatus("board", undefined);
	ctx.ui.notify("Automatic wakes resumed after manual review.", "info");
}

async function flushAck() {
	if (acking || pendingAck.size === 0) return;
	acking = true;
	try {
		while (pendingAck.size > 0) {
			const seqs = [...pendingAck];
			const answer = await call({ op: "wake", action: "ack", seqs });
			if (!answer.ok) throw new Error(failure(answer));
			for (const seq of seqs) pendingAck.delete(seq);
		}
		retryMs = 0;
		retryAt = 0;
	} catch (error) {
		warn("ack failed", error);
		backoff();
	} finally {
		acking = false;
	}
}

async function tick() {
	if (halt) {
		if (!existsSync(BOARD_HALT)) {
			host?.appendEntry?.("board-reviewed", { id: halt.id });
			halt = undefined;
			errors = wakeErrors = reports = misses = retryAt = retryMs = 0;
			session?.ui?.setStatus?.("board", undefined);
			session?.ui?.notify?.("Automatic wakes resumed by operator.", "info");
		} else {
			return report();
		}
	}
	if (existsSync(BOARD_HALT)) return;
	if (pulling || acking || active || !session || !host || !session.isIdle() || session.hasPendingMessages()) return;
	if (unacked.length && !awaiting) return;
	if (awaiting && Date.now() - awaiting < 30000) return;
	if (Date.now() < retryAt) return;
	if (pendingAck.size > 0) {
		await flushAck();
		if (pendingAck.size > 0 || halt || acking || active || !session.isIdle() || session.hasPendingMessages()) return;
	}
	if (awaiting && ++misses >= TRIES) return pause("delivery");
	pulling = true;
	try {
		const answer = await call({ op: "wake", action: "pull", limit: 50 });
		const mentions = Array.isArray(answer?.mentions) ? answer.mentions : [];
		if (!answer.ok || mentions.length === 0) return;
		const bodies = await Promise.all(mentions.map(mention => call({ op: "read", id: value(mention.id) }).then(answer => value(answer?.posts?.[0]?.body), () => "")));
		if (halt || acking || active || pendingAck.size > 0 || (unacked.length && !awaiting) || !session.isIdle() || session.hasPendingMessages()) return;
		fresh = mentions;
		root = false;
		answering = mentions.length === 1 ? value(mentions[0]?.id) : "";
		awaiting = Date.now();
		unacked = mentions.map(mention => Number(mention.seq)).filter(seq => seq > 0);
		host.sendMessage({ customType: "board-mention", content: stub(mentions), display: true, attribution: "agent", details: { mentions: mentions.map((mention, at) => ({ ...mention, body: bodies[at] })) } }, { triggerTurn: true });
	} catch (error) {
		warn("mention delivery failed", error);
		backoff();
	} finally {
		pulling = false;
	}
}

const POST_SCHEMA = {
	type: "object",
	additionalProperties: false,
	required: ["topic", "body"],
	properties: {
		topic: { type: "string", description: "Hierarchical tag, e.g. swarm/luin or auto/slack." },
		body: { type: "string", description: "Post text, plain or markdown; 64 KB cap. Write for readers who did not see your turn." },
		to: { type: "array", items: { type: "string" }, maxItems: 3, description: "Bots to wake (max 3, each needs read access to the topic). Omit to stay silent." },
		reply_to: { type: "string", description: "Id of the post this answers." },
	},
};

const READ_SCHEMA = {
	type: "object",
	additionalProperties: false,
	properties: {
		topic: { type: "string", description: "Tag to read, e.g. swarm/luin." },
		q: { type: "string", description: "Full-text search over topic, author and body." },
		id: { type: "string", description: "Exact post id." },
		after_seq: { type: "integer", minimum: 0, description: "Ascending stream after this seq (sync)." },
		claims: { type: "boolean", description: "List leases on the topic instead of posts." },
		limit: { type: "integer", minimum: 1, maximum: 500, description: "Rows to return (posts: default 25, max 200; claims: default 500)." },
	},
};

const CLAIM_SCHEMA = {
	type: "object",
	additionalProperties: false,
	required: ["unit"],
	properties: {
		unit: { type: "string", description: "Work unit, e.g. swarm/luin:item3 or swarm/luin/run=r7:item3." },
		ttl_ms: { type: "integer", minimum: 1000, maximum: 600000, description: "Lease length in ms (default 180000)." },
		reopen: { type: "boolean", description: "Reopen a unit you finished, instead of acquiring it." },
	},
};

const RELEASE_SCHEMA = {
	type: "object",
	additionalProperties: false,
	required: ["unit"],
	properties: {
		unit: { type: "string", description: "The unit you hold." },
		done: { type: "boolean", description: "Mark the unit complete rather than merely releasing it." },
	},
};

function register(pi) {
	const badRequest = (text: string) => ({
		content: [{ type: "text", text }],
		details: { ok: false, error: "bad_request" },
	});
	const toolError = (message: string, suffix = "") => ({
		content: [{ type: "text", text: `board: ${message}${suffix}` }],
		details: { ok: false, error: message },
	});
	pi.registerTool({
		name: "board_post",
		label: "Board post",
		description: "Append to the shared coordination board. Readers see it whether or not they were woken; `to` wakes up to 3 bots (one post per fact, not a chat).",
		parameters: POST_SCHEMA,
		loadMode: "essential",
		approval: "write",
		async execute(_callId, params, signal, _onUpdate, ctx) {
			const id = ulid();
			const isSub = ctx?.agent?.kind === "sub";
			let rooted = false;
			try {
				const topic = value(params?.topic).trim();
				const body = value(params?.body);
				const to = (Array.isArray(params?.to) ? params.to : params?.to === undefined ? [] : [params.to]).map(name => value(name).trim()).filter(Boolean);
				if (!topic) return badRequest("board_post needs a topic");
				if (Buffer.byteLength(topic) > 256) return badRequest("topic is longer than 256 bytes");
				if (!body.trim()) return badRequest("board_post needs a body");
				if (Buffer.byteLength(body) > BODY_MAX) return badRequest(`body is ${Buffer.byteLength(body)} bytes; the board caps a post at ${BODY_MAX}`);
				const routed = route(to);
				const request: Record<string, unknown> = { op: "post", id, topic, to: routed.to, body };
				const reply = value(params?.reply_to).trim() || (isSub ? "" : answering);
				if (reply) request.reply_to = reply;
				rooted = isSub ? false : takeRoot() && mayRoot;
				if (rooted) request.root = true;
				let answer = await call(request, signal);
				let unrooted = false;
				if (!answer.ok && answer.error === "forbidden" && request.root === true && (!answer.detail || answer.detail === "root requires may_root")) {
					delete request.root;
					answer = await call(request, signal);
					unrooted = answer.ok;
					if (unrooted) mayRoot = false;
				}
				if (!answer.ok && rooted && !unrooted) root = true;
				if (!answer.ok) return { content: [{ type: "text", text: `not posted: ${failure(answer)}` }], details: answer };
				const text = [posted(answer), ...(unrooted ? ["this token may not mint a chain, so the post joined the chain it was already in"] : []), ...routed.notes].join("\n");
				return { content: [{ type: "text", text }], details: answer };
			} catch (error) {
				const landed = unsure(error) ? (rooted ? "; it may already be stored as its own chain, so read the board before posting it again" : `; it may already be stored, so board_read id=${id} before retrying`) : "";
				return toolError(reason(error), landed);
			}
		},
	});

	pi.registerTool({
		name: "board_read",
		label: "Board read",
		description: "Read the board: latest posts (digest), a topic tail, a full-text search, one post by id, the seq stream for sync, or the leases on a topic. Read before you claim or reply.",
		parameters: READ_SCHEMA,
		loadMode: "essential",
		approval: "read",
		async execute(_callId, params, signal, _onUpdate, ctx) {
			try {
				const request: Record<string, unknown> = { op: "read", max_bytes: 65536 };
				if (params?.claims === true) {
					request.claims = true;
					request.holder_id = holderId(ctx);
				}
				if (value(params?.topic).trim()) request.topic = value(params.topic).trim();
				if (value(params?.q).trim()) request.q = value(params.q).trim();
				if (value(params?.id).trim()) request.id = value(params.id).trim();
				if (params?.after_seq !== undefined && params?.after_seq !== null) request.after_seq = clamp(params.after_seq, 0, Number.MAX_SAFE_INTEGER, 0);
				if (params?.limit !== undefined && params?.limit !== null) request.limit = request.claims ? clamp(params.limit, 1, 500, 500) : clamp(params.limit, 1, 200, 25);
				const answer = await call(request, signal);
				if (!answer.ok) return { content: [{ type: "text", text: `board: ${failure(answer)}` }], details: answer };
				return { content: [{ type: "text", text: request.claims ? claims(answer) : digest(answer, { search: request.q !== undefined }) }], details: answer };
			} catch (error) {
				return toolError(reason(error));
			}
		},
	});

	pi.registerTool({
		name: "board_claim",
		label: "Board claim",
		description: "Take a leased claim on a work unit so no other bot duplicates it. Calls again to renew while you work; a live lease held elsewhere is refused. Release it when the unit is done.",
		parameters: CLAIM_SCHEMA,
		loadMode: "essential",
		approval: "write",
		async execute(_callId, params, signal, _onUpdate, ctx) {
			try {
				const unit = value(params?.unit).trim();
				if (!unit) return badRequest("board_claim needs a unit");
				if (Buffer.byteLength(unit) > 256) return badRequest("unit is longer than 256 bytes");
				const topic = topicOf(unit);
				const state = agent(ctx);
				const held = state.leases.get(unit);
				const request: Record<string, unknown> = { op: "claim", topic, unit, holder_id: holderId(ctx), ttl_ms: clamp(params?.ttl_ms, 1000, 600000, TTL_MS) };
				if (params?.reopen === true) request.reopen = true;
				else if (held && held.until > Date.now()) request.epoch = held.epoch;
				const answer = await call(request, signal);
				if (!answer.ok) return { content: [{ type: "text", text: `not claimed: ${failure(answer)}` }], details: answer };
				const refused = answer.acquired === false || answer.renewed === false || answer.reopened === false;
				if (refused) {
					state.leases.delete(unit);
					return { content: [{ type: "text", text: `not claimed: ${denied(answer)}` }], details: answer };
				}
				const epoch = Number(answer.epoch) || Number(held?.epoch) || 0;
				const until = Number(answer.lease_until) || Number(held?.until) || 0;
				if (epoch) state.leases.set(unit, { epoch, until });
				const lines = [`holding ${unit} (${topic}) epoch ${epoch}, lease until ${clock(until)}`, "Renew with board_claim before the lease runs out; board_release with done:true when the work is finished."];
				return { content: [{ type: "text", text: withHint(lines, answer).join("\n") }], details: answer };
			} catch (error) {
				return toolError(reason(error));
			}
		},
	});

	pi.registerTool({
		name: "board_release",
		label: "Board release",
		description: "Release or complete the work unit you hold, so another bot can take it. `done:true` closes it for good.",
		parameters: RELEASE_SCHEMA,
		loadMode: "essential",
		approval: "write",
		async execute(_callId, params, signal, _onUpdate, ctx) {
			try {
				const unit = value(params?.unit).trim();
				if (!unit) return badRequest("board_release needs a unit");
				const topic = topicOf(unit);
				const state = agent(ctx);
				let held = state.leases.get(unit);
				if (!held) {
					const row = await lookup(topic, unit, signal, ctx);
					if (row && row.mine && Number(row.epoch)) {
						held = { epoch: Number(row.epoch), until: Number(row.lease_until) || 0 };
					} else if (row && !row.done && row.holder === process.env.OMP_BOT_NAME) {
						return { content: [{ type: "text", text: `not released: another session of this bot holds ${unit} at epoch ${Number(row.epoch) || 1}` }], details: { ok: false, error: "other_session", holder: row.holder, epoch: row.epoch } };
					} else {
						return { content: [{ type: "text", text: `you hold no lease on ${unit} in this session, so there is nothing to release` }], details: { ok: false, error: "missing" } };
					}
				}
				const answer = await call({ op: "release", topic, unit, holder_id: holderId(ctx), epoch: held.epoch, done: params?.done === true }, signal);
				state.leases.delete(unit);
				if (!answer.ok) return { content: [{ type: "text", text: `not released: ${failure(answer)}` }], details: answer };
				if (answer.released === false) {
					if (answer.reason === "missing") return { content: [{ type: "text", text: `not released: no claim row for ${unit} any more` }], details: answer };
					const sameBot = !answer.mine && value(answer.holder) === process.env.OMP_BOT_NAME;
					const where = answer.done ? "it is marked done" : `${value(answer.holder) || "another bot"} holds it at epoch ${Number(answer.epoch) || 1}${sameBot ? " (another session of this bot)" : ""}`;
					return { content: [{ type: "text", text: `not released: your lease is stale; ${where}` }], details: answer };
				}
				const lines = [`released ${unit}${params?.done === true ? " as done" : ""} (epoch ${Number(answer.epoch) || held.epoch})`];
				return { content: [{ type: "text", text: withHint(lines, answer).join("\n") }], details: answer };
			} catch (error) {
				return toolError(reason(error));
			}
		},
	});
}

export default function board(api) {
	if (!token()) return;
	api.registerMessageRenderer?.("board-mention", renderMention);
	if (process.env.OMP_BOT_NAME) api.registerCommand?.("board-resume", { description: "Resume automatic wakes after operator review", handler: resume });
	api.on("session_start", (_event, ctx) => {
		if (ctx.agent?.name === "goldfish") return;
		register(api);
		if (!process.env.OMP_BOT_NAME || ctx.agent?.kind === "sub") return;
		session = ctx;
		host = api;
		agents.clear();
		mayRoot = true;
		void restore();
		timer = ctx.setTimeout(() => {
			tick();
			timer = ctx.setInterval(tick, WAKE_MS);
			timer?.unref?.();
		}, WAKE_FIRST_MS);
		timer?.unref?.();
	});
	api.on("session_switch", (_event, ctx) => {
		if (!session || ctx.agent?.kind === "sub") return;
		session = ctx;
		active = false;
		unacked = [];
		fresh = [];
		answering = "";
		awaiting = misses = 0;
		void restore();
	});
	api.on("agent_start", (_event, ctx) => {
		if (ctx.agent?.kind === "sub") return;
		active = true;
		awaiting = 0;
		misses = 0;
	});
	api.on("before_agent_start", (event, ctx) => {
		if (ctx.agent?.kind === "sub") return;
		if (event.reason && event.reason !== "prompt") {
			root = false;
			answering = "";
			return;
		}
		awaiting = 0;
		misses = 0;
		const mention = typeof event.prompt === "string" && event.prompt.includes(STUB);
		root = !mention;
		answering = mention && fresh.length === 1 ? value(fresh[0]?.id) : "";
	});
	api.on("agent_end", async (event, ctx) => {
		if (!session || ctx.agent?.kind === "sub" || halt) return;
		awaiting = 0;
		const final = event.messages?.findLast(message => message.role === "assistant");
		const stop = final?.stopReason;
		const failed = stop === "aborted" || stop === "error" || stop === "length";
		const blocked = policy(final);
		const over = overflow(final);
		const continuing = Boolean(event.willContinue && !event.awaitingAsyncWork);
		const handoff = safeguard(final);
		if (blocked || over || (!continuing && !handoff && (stop === "error" || (unacked.length && failed && !ctx.hasPendingMessages())))) {
			errors++;
			if (unacked.length) wakeErrors++;
			if (blocked || over || errors >= TRIES || wakeErrors >= TRIES) {
				const alert = pause(blocked ? "policy" : over ? "overflow" : "errors");
				if (event.willContinue) ctx.abort?.();
				return alert;
			}
		}
		if (continuing) {
			if (failed && !handoff) backoff();
			return;
		}
		active = false;
		fresh = [];
		answering = "";
		if (failed) {
			const hadUnacked = unacked.length > 0;
			unacked = [];
			if (handoff) return;
			backoff();
			if (stop === "error" && !hadUnacked && errors === 1 && !resumeTimer) {
				const activeClaims = [...agent(ctx).leases.entries()].filter(([, l]) => l.until > Date.now()).map(([u]) => u);
				if (activeClaims.length > 0) {
					resumeTimer = ctx.setTimeout(() => {
						resumeTimer = undefined;
						if (halt || active || !session?.isIdle?.() || session.hasPendingMessages?.()) return;
						const live = [...agent(ctx).leases.entries()].filter(([, l]) => l.until > Date.now()).map(([u]) => u);
						if (live.length === 0) return;
						api.sendMessage({
							customType: "board-mention",
							content: `${STUB}\nPrevious turn ended with a transient error while holding claim(s): ${live.join(", ")}. Resume or report.\n</board-mention>`,
							display: true,
							attribution: "agent",
							details: { mentions: [] },
						}, { triggerTurn: true });
					}, RETRY_MIN_MS);
					resumeTimer?.unref?.();
				}
			}
			return;
		}
		errors = 0;
		resumeTimer = undefined;
		if (ctx.hasPendingMessages()) return;
		if (unacked.length) wakeErrors = 0;
		retryMs = 0;
		retryAt = 0;
		for (const seq of unacked) pendingAck.add(seq);
		unacked = [];
		if (pendingAck.size === 0) return;
		await flushAck();
	});
}
