import { spawn } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { appendFileSync, chmodSync, mkdirSync, readdirSync, readFileSync, rmdirSync, rmSync, writeFileSync } from "node:fs";
import { createServer, type Server } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { STATE } from "./paths";
import { shapeBM25, shapePlainSpill } from "./spotlight";
import { note } from "./wake-note";

const CAP = 8;
const GRACE = 2000;
const INLINE = 8192;

export function redactMonitorLine(line: string): string {
	return line
		.replace(/(authorization\s*:\s*(?:bearer|basic)\s+)[^\s,;]+/gi, "$1[REDACTED]")
		.replace(/((?:api[_-]?key|access[_-]?token|auth[_-]?token|token|password|passwd|secret)\s*[=:]\s*)[^\s,;]+/gi, "$1[REDACTED]")
		.replace(/\b(?:gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|xox[abpr]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b/g, "[REDACTED]");
}

const sha = (s: string) => createHash("sha256").update(s).digest("hex");
const sig = (g: number, s: NodeJS.Signals) => { try { process.kill(-g, s); } catch {} };
const stat = (p: string) => { try { const s = readFileSync(`/proc/${p}/stat`, "utf8"); return s.slice(s.lastIndexOf(")") + 2).split(" "); } catch { return []; } };
const live = (g: number) => { try { return readdirSync("/proc").some(p => { const f = stat(p); return f[2] === String(g) && f[0] !== "Z"; }); } catch { try { return process.kill(-g, 0); } catch { return false; } } };
const num = (v: unknown, d: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v != null && v !== "" && Number.isFinite(Number(v)) ? Number(v) : d));
const fail = (error: string, code = 1) => ({ ok: false, code, error });

export default function monitor(pi) {
	const name = process.env.OMP_BOT_NAME;
	if (!name) return;
	const botDir = join(STATE, "bots", name);
	const root = join(process.env.XDG_RUNTIME_DIR || tmpdir(), "omp-monitor");
	const dir = join(root, Buffer.byteLength(join(root, name, "monitor.sock")) < 100 ? name : sha(name).slice(0, 12));
	const sock = (process.env.OMP_MONITOR_SOCK = join(dir, "monitor.sock"));
	const mons = new Map<string, any>();
	const dying = new Set<number>();
	let server: Server | undefined;

	const qualify = (m, raw: string) => {
		const text = raw.replace(/\r$/, "");
		return !text.trim() || /^idle$/i.test(text.trim()) || m.grep?.test(text) === false ? undefined : redactMonitorLine(text);
	};
	const push = (m, text: string) => {
		m.pending.push(text);
		m.bytes += text.length + 1;
		m.lastEvent = Date.now();
		while (m.bytes > 131072 && m.pending.length > 1) (m.bytes -= m.pending.shift().length + 1), m.omitted++;
		m.timer ??= setTimeout(() => flush(m), Math.max(m.debounce, m.lastWake + m.cooldown - Date.now()));
	};
	const line = (m, raw: string) => {
		const text = qualify(m, raw);
		if (text === undefined) return;
		const h = sha(text);
		const dup = m.seen.delete(h) || h === m.last;
		m.seen.set((m.last = h), 1);
		if (m.seen.size > 64) m.seen.delete(m.seen.keys().next().value);
		if (!dup) push(m, text);
	};
	const flush = m => {
		m.timer = undefined;
		if (!m.pending.length) return m.ended && stop(m);
		const head = `[monitor:${m.id}] (${m.mode}, ${m.pending.length} lines${m.omitted ? `, ${m.omitted} omitted` : ""}, log=${m.log})`;
		const body = m.pending.join("\n");
		Object.assign(m, { pending: [], bytes: 0, omitted: 0 });
		let text = `${head}\n${body}`;
		if (Buffer.byteLength(text) > m.maxBytes) {
			const opts = { body, spillPath: join(dir, `${m.id}-${Date.now()}.spill`), totalBytes: Buffer.byteLength(body), source: m.cmd.join(" "), maxBytes: m.maxBytes - Buffer.byteLength(head) - 1 };
			writeFileSync(opts.spillPath, body, { mode: 0o600 });
			let shaped = "";
			try { shaped = shapeBM25(opts).text; } catch {}
			text = `${head}\n${shaped && Buffer.byteLength(shaped) <= opts.maxBytes ? shaped : shapePlainSpill(opts).text}`;
		}
		note(botDir, text, 0, false);
		m.lastWake = Date.now();
		m.wakes++;
		if (m.once || m.ended) stop(m);
	};
	const run = m => {
		const sh = m.cmd.length === 1;
		const child = spawn(sh ? "sh" : m.cmd[0], sh ? ["-c", m.cmd[0]] : m.cmd.slice(1), { detached: true, stdio: ["ignore", "pipe", "pipe"] });
		child.on("error", () => {});
		if (!child.pid) return false;
		Object.assign(m, { child, pgid: child.pid });
		const bufs = ["", ""];
		const feed = (i: number) => (chunk: Buffer) => {
			if (m.stopped) return;
			if ((m.logBytes += chunk.length) > 4 << 20) (m.logBytes = chunk.length), writeFileSync(m.log, "");
			appendFileSync(m.log, chunk);
			const parts = (bufs[i] + chunk.toString("utf8")).split("\n");
			bufs[i] = parts.pop() ?? "";
			for (const p of parts) m.every ? m.out.push(p) : line(m, p);
		};
		child.stdout.on("data", feed(0));
		child.stderr.on("data", feed(1));
		child.on("close", (code, signal) => {
			m.child = undefined;
			if (m.stopped) return;
			const rest = bufs.filter(Boolean);
			if (!m.every) return rest.forEach(p => line(m, p)), (m.ended = true), push(m, `[exit ${code ?? signal}]`);
			sig(child.pid!, "SIGTERM");
			const lines = [...m.out.splice(0), ...rest].map(l => qualify(m, l)).filter(l => l !== undefined);
			const d = sha(lines.join("\n"));
			if (d !== m.digest && lines.length) lines.forEach(l => push(m, l));
			m.digest = d;
		});
		return true;
	};
	const stop = (m, sync = false) => {
		mons.delete(m.id);
		m.stopped = true;
		clearTimeout(m.timer);
		clearInterval(m.tick);
		rmSync(m.log, { force: true });
		if (!m.pgid) return;
		sig(m.pgid, "SIGTERM");
		dying.add(m.pgid);
		if (!sync) setTimeout(() => (dying.delete(m.pgid), live(m.pgid) && sig(m.pgid, "SIGKILL")), GRACE).unref();
	};
	const start = r => {
		if (mons.size >= CAP) return fail(`limit of ${CAP} live monitors reached`);
		const id = r.name ? String(r.name) : `m-${randomBytes(3).toString("hex")}`;
		if (!/^[A-Za-z0-9_.-]{1,48}$/.test(id) || mons.has(id)) return fail(`invalid or duplicate monitor id ${id}`);
		if (!Array.isArray(r.cmd) || !r.cmd.length) return fail("missing command after --", 2);
		const every = r.every == null ? 0 : num(r.every, 1, 1, 86400);
		const m = { id, every, mode: every ? `every ${every}s` : "stream", cmd: r.cmd.map(String), grep: r.grep ? new RegExp(r.grep) : undefined, once: !!r.once, debounce: num(r.debounce, 1000, 0, 60000), cooldown: num(r.cooldown, 5000, 0, 86400000), maxBytes: num(r.max_bytes, INLINE, 1024, INLINE), log: join(dir, `${id}.log`), pending: [], out: [], bytes: 0, omitted: 0, seen: new Map(), last: "", digest: "", wakes: 0, lastWake: 0, lastEvent: 0, logBytes: 0, started: Date.now() } as any;
		writeFileSync(m.log, "", { mode: 0o600 });
		if (!run(m)) return rmSync(m.log, { force: true }), fail(`cannot spawn ${m.cmd[0]}`);
		mons.set(id, m);
		if (every) m.tick = setInterval(() => m.child || run(m), every * 1000);
		return { ok: true, data: { id, pgid: m.pgid, log: m.log } };
	};
	const handle = r => {
		if (r?.v !== 1) return fail("wire version must be 1", 2);
		if (r.op === "start") return start(r);
		if (r.op === "list") return { ok: true, data: [...mons.values()].map(m => ({ id: m.id, mode: m.mode, pid: m.child?.pid ?? null, pgid: m.pgid, uptime_s: Math.round((Date.now() - m.started) / 1000), wakes_sent: m.wakes, last_event_ts: m.lastEvent || null, cmd: m.cmd.join(" ") })) };
		const ids = r.op === "stop" && r.all ? [...mons.keys()] : [String(r.id)];
		if (!r.all && !mons.has(ids[0])) return fail(`unknown monitor ${r.id}`);
		if (r.op === "stop") return ids.forEach(id => stop(mons.get(id))), { ok: true, data: ids };
		if (r.op === "tail") return { ok: true, data: readFileSync(mons.get(ids[0]).log, "utf8").split("\n").slice(-num(r.lines, 50, 1, 100000) - 1).map(redactMonitorLine).join("\n") };
		return fail(`unknown op ${r.op}`, 2);
	};
	const dispose = () => {
		if (!server) return;
		server.close();
		server = undefined;
		for (const m of [...mons.values()]) stop(m, true);
		for (const end = Date.now() + GRACE; [...dying].some(live) && Date.now() < end; ) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 25);
		for (const g of dying) sig(g, "SIGKILL");
		dying.clear();
		rmSync(dir, { recursive: true, force: true });
		try { rmdirSync(root); } catch {}
		process.off("exit", dispose).off("SIGINT", onInt).off("SIGTERM", onTerm);
	};
	const onSig = (s: NodeJS.Signals) => { const solo = process.listenerCount(s) <= 1; dispose(); if (solo) process.kill(process.pid, s); };
	const onInt = () => onSig("SIGINT");
	const onTerm = () => onSig("SIGTERM");
	const mount = () => {
		if (server) return;
		mkdirSync(dir, { recursive: true, mode: 0o700 });
		chmodSync(dir, 0o700);
		rmSync(sock, { force: true });
		server = createServer(c => {
			let buf = "";
			c.setEncoding("utf8").on("error", () => c.destroy());
			c.on("data", d => {
				const i = (buf += d).indexOf("\n");
				if (i < 0 && buf.length <= 65536) return;
				c.removeAllListeners("data");
				let res;
				try { res = i < 0 ? fail("request too large", 2) : handle(JSON.parse(buf.slice(0, i))); } catch (e) { res = fail(String((e as Error).message)); }
				c.end(`${JSON.stringify({ v: 1, ...res })}\n`);
			});
		});
		server.listen(sock, () => chmodSync(sock, 0o600));
		process.on("exit", dispose).on("SIGINT", onInt).on("SIGTERM", onTerm);
	};
	pi.on("session_start", (_event, ctx) => ctx?.agent?.kind === "sub" || mount());
	pi.on("session_shutdown", (_event, ctx) => ctx?.agent?.kind === "sub" || dispose());
}
