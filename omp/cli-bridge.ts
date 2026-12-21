import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as net from "node:net";
import * as os from "node:os";
import * as path from "node:path";

export const MCP_CLI_WIRE_VERSION = 1;
export type CliResult = { stdout: string; stderr: string; exitCode: number };
export type BridgeTool = {
	name: string;
	description?: string;
	parameters?: unknown;
	sourceInfo?: { source?: string; path?: string; scope?: string };
	mcpServerName?: string;
	mcpToolName?: string;
};
type BridgedEntry = {
	name: string;
	server: string;
	sub: string;
	single: boolean;
	description: string;
	schema: Record<string, unknown>;
};
export type BridgeHost = {
	sessionId: () => string;
	tools: () => BridgeTool[];
	schemaOf?: (tool: BridgeTool) => Record<string, unknown> | undefined;
	call: (name: string, args: Record<string, unknown>) => Promise<any>;
	skipHintNames?: () => ReadonlySet<string>;
};

const SHIM_RE = /^[A-Za-z0-9_][A-Za-z0-9_.-]*$/;
const EXTRA_SKIP = new Set(["init_experiment", "run_experiment", "log_experiment", "update_notes", "done"]);
const INPUT_LIMIT = 16 * 1024 * 1024;
const done = (stdout: string, stderr = "", exitCode = 0): CliResult => ({ stdout, stderr, exitCode });
const isRecord = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const quotePosix = (arg: string): string => `'${arg.replaceAll("'", "'\\''")}'`;
const sanitizePart = (value: string, fallback: string): string => value.toLowerCase().replace(/[^a-z0-9_]+/g, "_").replace(/_+/g, "_").replace(/^_+|_+$/g, "") || fallback;
const sanitizeId = (value: string): string => value.replace(/[^A-Za-z0-9_.-]+/g, "").slice(0, 36) || `${process.pid}-${Date.now().toString(36)}`;
const bridgeBin = (dir: string): boolean => path.basename(dir) === "bin" && /^mcp-[A-Za-z0-9_.-]+$/.test(path.basename(path.dirname(dir))) && path.basename(path.dirname(path.dirname(dir))) === "omp";
const stripBin = (pathValue: string, binDir: string): string => pathValue.split(path.delimiter).filter((d) => d && d !== binDir && !bridgeBin(d)).join(path.delimiter);
const displayCmd = (entry: BridgedEntry): string => (entry.single ? entry.server : `${entry.server} ${entry.sub}`);

function findExecutable(name: string, pathValue: string): string | undefined {
	for (const dir of pathValue.split(path.delimiter)) {
		if (!dir) continue;
		const file = path.join(dir, name);
		try {
			fs.accessSync(file, fs.constants.X_OK);
			if (fs.statSync(file).isFile()) return file;
		} catch {}
	}
	return undefined;
}

function normalizeSchema(raw: unknown): Record<string, unknown> {
	if (!raw || typeof raw !== "object") return { type: "object", properties: {} };
	try {
		const obj = raw as Record<string, unknown>;
		const plain = typeof obj.toJsonSchema === "function" ? (obj.toJsonSchema as () => unknown)() : obj;
		if (isRecord(plain)) return JSON.parse(JSON.stringify(plain)) as Record<string, unknown>;
	} catch {}
	return { type: "object", properties: {} };
}

function routeTool(tool: BridgeTool, skip: ReadonlySet<string>, schemaOf?: (t: BridgeTool) => Record<string, unknown> | undefined): BridgedEntry | undefined {
	const name = tool?.name;
	if (!name || skip.has(name) || EXTRA_SKIP.has(name) || tool.sourceInfo?.source === "builtin") return undefined;
	const schema = normalizeSchema(schemaOf?.(tool) ?? tool.parameters);
	const description = String(tool.description ?? "").replace(/\s+/g, " ").trim();
	const isMcp = tool.sourceInfo?.source === "mcp" || typeof tool.mcpServerName === "string" || name.startsWith("mcp__");
	if (isMcp) {
		let server: string;
		let sub: string;
		if (tool.mcpServerName && tool.mcpToolName) {
			server = sanitizePart(tool.mcpServerName, "server");
			const rawSub = sanitizePart(tool.mcpToolName, "tool");
			sub = rawSub.startsWith(`${server}_`) ? rawSub.slice(server.length + 1) : rawSub;
		} else if (name.startsWith("mcp__")) {
			const tail = name.slice(5);
			const sep = tail.indexOf("_");
			server = sep > 0 ? sanitizePart(tail.slice(0, sep), "server") : "mcp";
			sub = sep > 0 ? sanitizePart(tail.slice(sep + 1), "tool") : sanitizePart(tail, "tool");
		} else {
			server = sanitizePart(tool.mcpServerName || "mcp", "server");
			sub = sanitizePart(tool.mcpToolName || name, "tool");
		}
		return { name, server, sub, single: false, description, schema };
	}
	if (name.startsWith("board_") && name.length > 6) {
		return { name, server: "board", sub: name.slice(6), single: false, description, schema };
	}
	return { name, server: name, sub: name, single: true, description, schema };
}

function schemaType(prop: Record<string, unknown>): string {
	if (typeof prop.type === "string") return prop.type;
	if (Array.isArray(prop.type)) {
		const hit = prop.type.find((t) => typeof t === "string" && t !== "null");
		if (typeof hit === "string") return hit;
	}
	return Array.isArray(prop.enum) ? "enum" : "any";
}

function compactParams(schema: Record<string, unknown>): string {
	const props = isRecord(schema.properties) ? schema.properties : {};
	const req = new Set(Array.isArray(schema.required) ? schema.required.filter((k): k is string => typeof k === "string") : []);
	const keys = Object.keys(props);
	if (keys.length === 0) return "{}";
	return `{ ${keys.map((k) => `${k}${req.has(k) ? "" : "?"}: ${schemaType(isRecord(props[k]) ? props[k] : {})}`).join("; ")} }`;
}

function renderDescribe(entry: BridgedEntry, includeSchema: boolean): string {
	const props = isRecord(entry.schema.properties) ? entry.schema.properties : {};
	const req = new Set(Array.isArray(entry.schema.required) ? entry.schema.required.filter((k): k is string => typeof k === "string") : []);
	const lines = [`Usage: ${displayCmd(entry)} [FLAGS | --json '{...}' | @FILE | -]`];
	if (entry.description) lines.push(entry.description);
	const keys = Object.keys(props);
	if (keys.length > 0) {
		lines.push("Flags:");
		for (const k of keys) {
			const p = isRecord(props[k]) ? props[k] : {};
			const desc = typeof p.description === "string" ? `  ${p.description.replace(/\s+/g, " ").trim()}` : "";
			lines.push(`  --${k} <${schemaType(p)}>${req.has(k) ? " (required)" : ""}${desc}`);
		}
	}
	if (includeSchema) lines.push(`JSON schema:\n${JSON.stringify(entry.schema, null, 2)}`);
	return `${lines.join("\n")}\n`;
}

function listing(entries: BridgedEntry[], argv: string[]): CliResult {
	const json = argv.includes("--json");
	const server = argv.find((a) => a !== "--json");
	const rows = entries
		.filter((e) => server === undefined || e.server === server)
		.map((e) => ({ server: e.server, tool: e.sub, name: e.name, command: displayCmd(e), params: compactParams(e.schema), description: e.description }));
	if (server !== undefined && rows.length === 0) return done("", `mcp: unknown server: ${server}\n`, 1);
	if (json) return done(`${JSON.stringify(rows, null, 2)}\n`);
	return done(rows.map((r) => `${r.command} ${r.params}${r.description ? `  ${r.description}` : ""}\n`).join(""));
}

function resolveEntry(entries: BridgedEntry[], argv: string[]): { entry: BridgedEntry; rest: string[] } | CliResult {
	const [first, second, ...more] = argv;
	if (!first) return done("", "mcp: missing <server.tool>\n", 2);
	const exact = entries.find((e) => e.name === first || (!e.single && (first === `${e.server}.${e.sub}` || first === `${e.server}/${e.sub}`)));
	if (exact) return { entry: exact, rest: argv.slice(1) };
	if (!entries.some((e) => e.server === first)) return done("", `mcp: unknown server or tool: ${first}; run \`mcp list\`\n`, 1);
	if (second === undefined || second === "list" || second === "--help" || second === "-h") return listing(entries, [first]);
	const hit = entries.find((e) => e.server === first && e.sub === second);
	return hit ? { entry: hit, rest: more } : done("", `mcp: unknown tool ${first} ${second}; run \`${first} --help\`\n`, 1);
}

function readJsonPayload(raw: string, cwd: string, stdin: string): Record<string, unknown> {
	let text = raw;
	if (raw === "-") text = stdin;
	else if (raw.startsWith("@")) {
		const buf = fs.readFileSync(path.resolve(cwd || process.cwd(), raw.slice(1)));
		if (buf.length > INPUT_LIMIT) throw new Error(`input exceeds ${INPUT_LIMIT} bytes`);
		text = buf.toString("utf8");
	}
	if (Buffer.byteLength(text, "utf8") > INPUT_LIMIT) throw new Error(`input exceeds ${INPUT_LIMIT} bytes`);
	let parsed: unknown;
	try { parsed = JSON.parse(text); } catch (e) { throw new Error(`invalid JSON: ${e instanceof Error ? e.message : String(e)}`); }
	if (!isRecord(parsed)) throw new Error("JSON payload must be an object");
	return parsed;
}

function matchPropKey(flag: string, props: Record<string, unknown>): string | undefined {
	if (Object.hasOwn(props, flag)) return flag;
	const under = flag.replaceAll("-", "_");
	if (Object.hasOwn(props, under)) return under;
	const camel = flag.replace(/-([a-z])/g, (_, ch: string) => ch.toUpperCase());
	return Object.hasOwn(props, camel) ? camel : undefined;
}

function coerceScalar(raw: string, prop: Record<string, unknown>, flagName: string): unknown {
	const t = schemaType(prop);
	let val: unknown = raw;
	if (t === "integer") {
		if (!/^-?\d+$/.test(raw.trim())) throw new Error(`--${flagName} expects integer, got ${JSON.stringify(raw)}`);
		val = Number(raw.trim());
	} else if (t === "number") {
		const n = Number(raw.trim());
		if (!Number.isFinite(n)) throw new Error(`--${flagName} expects number, got ${JSON.stringify(raw)}`);
		val = n;
	} else if (t === "boolean") {
		const v = raw.trim().toLowerCase();
		if (v === "true" || v === "1" || v === "yes") val = true;
		else if (v === "false" || v === "0" || v === "no") val = false;
		else throw new Error(`--${flagName} expects boolean, got ${JSON.stringify(raw)}`);
	} else if (t === "object") {
		let parsed: unknown;
		try { parsed = JSON.parse(raw); } catch { throw new Error(`--${flagName} expects JSON object`); }
		if (!isRecord(parsed)) throw new Error(`--${flagName} expects JSON object`);
		val = parsed;
	}
	if (Array.isArray(prop.enum) && !prop.enum.includes(val)) {
		throw new Error(`--${flagName} must be one of: ${prop.enum.join(", ")}`);
	}
	return val;
}

function parseCallArgs(entry: BridgedEntry, rest: string[], cwd: string, stdin: string): { ok: true; args: Record<string, unknown> } | { ok: false; result: CliResult } {
	const props = isRecord(entry.schema.properties) ? entry.schema.properties : {};
	const allowExtra = Object.keys(props).length === 0 || entry.schema.additionalProperties === true;
	const args: Record<string, unknown> = {};
	const tokens = rest.length === 0 && stdin.trim() ? ["-"] : rest;
	for (let i = 0; i < tokens.length; i++) {
		const tok = tokens[i];
		if (tok === "--help" || tok === "-h") return { ok: false, result: done(renderDescribe(entry, false)) };
		if (tok === "-" || tok.startsWith("@")) { Object.assign(args, readJsonPayload(tok, cwd, stdin)); continue; }
		if (tok === "-j" || tok === "--json" || tok.startsWith("--json=")) {
			const payload = tok.startsWith("--json=") ? tok.slice(7) : tokens[++i];
			if (payload === undefined) return { ok: false, result: done("", `mcp: missing value for ${tok}\n`, 2) };
			Object.assign(args, readJsonPayload(payload, cwd, stdin));
			continue;
		}
		if (!tok.startsWith("--") || tok === "--") return { ok: false, result: done("", `mcp: unexpected argument: ${tok}\n`, 2) };
		const eq = tok.indexOf("=");
		const rawName = eq >= 0 ? tok.slice(2, eq) : tok.slice(2);
		const inlineVal = eq >= 0 ? tok.slice(eq + 1) : undefined;
		if (inlineVal === undefined && rawName.startsWith("no-")) {
			const negKey = matchPropKey(rawName.slice(3), props);
			if (negKey && schemaType(isRecord(props[negKey]) ? props[negKey] : {}) === "boolean") {
				args[negKey] = false;
				continue;
			}
		}
		const key = matchPropKey(rawName, props) ?? (allowExtra ? rawName : undefined);
		if (!key) return { ok: false, result: done("", `mcp: unknown flag: --${rawName}\n`, 2) };
		const prop = isRecord(props[key]) ? props[key] : {};
		const t = schemaType(prop);
		if (t === "boolean") {
			if (inlineVal !== undefined) args[key] = coerceScalar(inlineVal, prop, rawName);
			else if (i + 1 < tokens.length && /^(true|false|1|0|yes|no)$/i.test(tokens[i + 1])) args[key] = coerceScalar(tokens[++i], prop, rawName);
			else args[key] = true;
			continue;
		}
		const rawVal = inlineVal !== undefined ? inlineVal : tokens[++i];
		if (rawVal === undefined) return { ok: false, result: done("", `mcp: missing value for --${rawName}\n`, 2) };
		if (t === "array") {
			const itemSchema = isRecord(prop.items) ? prop.items : {};
			if (rawVal.trim().startsWith("[")) {
				let arr: unknown;
				try { arr = JSON.parse(rawVal); } catch { return { ok: false, result: done("", `mcp: --${rawName} expects JSON array\n`, 2) }; }
				if (!Array.isArray(arr)) return { ok: false, result: done("", `mcp: --${rawName} expects array\n`, 2) };
				args[key] = arr;
			} else {
				const prev = Array.isArray(args[key]) ? (args[key] as unknown[]) : [];
				prev.push(coerceScalar(rawVal, itemSchema, rawName));
				args[key] = prev;
			}
		} else {
			args[key] = coerceScalar(rawVal, prop, rawName);
		}
	}
	const required = Array.isArray(entry.schema.required) ? entry.schema.required.filter((k): k is string => typeof k === "string") : [];
	for (const reqKey of required) {
		if (!Object.hasOwn(args, reqKey) || args[reqKey] === undefined) {
			return { ok: false, result: done("", `mcp: missing required argument: --${reqKey}\n`, 2) };
		}
	}
	return { ok: true, args };
}

function formatToolResult(result: any): CliResult {
	const isErr = result?.isError === true || result?.details?.isError === true;
	const textParts = Array.isArray(result?.content)
		? result.content.filter((p: any) => p?.type === "text" && typeof p.text === "string").map((p: any) => p.text)
		: [];
	let out = "";
	if (!isErr && isRecord(result?.details?.structured)) out = JSON.stringify(result.details.structured, null, 2);
	else if (textParts.length > 0) out = textParts.join("\n");
	else if (typeof result === "string") out = result;
	else if (isRecord(result?.details) && Object.keys(result.details).length > 0) out = JSON.stringify(result.details, null, 2);
	if (out && !out.endsWith("\n")) out += "\n";
	return isErr ? done("", out || "mcp: tool failed\n", 1) : done(out);
}

function mcpClientScript(runtime: string): string {
	return `#!${runtime}
const fs = require("node:fs");
const net = require("node:net");
const USAGE = "Usage:\\n  mcp list [--json] [<server>]\\n  mcp describe <server.tool|tool>\\n  mcp call <server.tool|tool> [--flag val ... | --json '{...}' | @FILE | -]\\n  <server> <tool> [ARGS]\\n";
const argv = process.argv.slice(2);
const [op, ...rest] = argv;
if (!op || op === "help" || op === "--help" || op === "-h") { process.stdout.write(USAGE); process.exit(0); }
const sock = process.env.OMP_MCP_SOCK;
if (!sock) { process.stderr.write("mcp: OMP_MCP_SOCK is not set\\n"); process.exit(2); }
const isPiped = () => { try { const st = fs.fstatSync(0); return st.isFIFO() || st.isFile(); } catch { return false; } };
const readStdin = async () => { const c = []; for await (const x of process.stdin) c.push(x); return Buffer.concat(c).toString("utf8"); };
(async () => {
  const readsStdin = rest.includes("-") || (op === "call" && rest.every((a) => !a.startsWith("-")) && isPiped());
  const stdin = readsStdin ? await readStdin() : "";
  const req = JSON.stringify({ v: ${MCP_CLI_WIRE_VERSION}, argv, cwd: process.cwd(), stdin }) + "\\n";
  const socket = net.connect(sock, () => socket.write(req));
  let reply = "";
  socket.setEncoding("utf8");
  socket.on("data", (chunk) => { reply += chunk; });
  socket.on("error", (err) => { process.stderr.write("mcp: bridge unavailable at " + sock + " (" + err.message + ")\\n"); process.exit(1); });
  socket.on("close", () => {
    let parsed;
    try { parsed = JSON.parse(reply); } catch { process.stderr.write("mcp: bridge closed without reply\\n"); process.exit(1); }
    if (parsed.stdout) process.stdout.write(parsed.stdout);
    if (parsed.stderr) process.stderr.write(parsed.stderr);
    process.exit(typeof parsed.exitCode === "number" ? parsed.exitCode : 0);
  });
})();
`;
}

export class MCPCliBridge {
	readonly #host: BridgeHost;
	readonly #skip: ReadonlySet<string>;
	#sessionKey: string | undefined;
	#sock = "";
	#dir = "";
	#bin = "";
	#server: Promise<net.Server> | undefined;
	#netServer: net.Server | undefined;
	#shimKey = "";
	#writtenShims = new Set<string>();
	#signalsBound = false;
	readonly #onExit: () => void;
	readonly #onSigint: () => void;
	readonly #onSigterm: () => void;

	constructor(host: BridgeHost, skip: ReadonlySet<string>) {
		this.#host = host;
		this.#skip = skip;
		this.#onExit = () => this.dispose();
		this.#onSigint = () => this.#handleSignal("SIGINT");
		this.#onSigterm = () => this.#handleSignal("SIGTERM");
	}

	get sock(): string { this.#ensurePaths(); return this.#sock; }
	get bin(): string { this.#ensurePaths(); return this.#bin; }

	childEnv(env: NodeJS.ProcessEnv): NodeJS.ProcessEnv {
		this.#ensurePaths();
		const key = Object.keys(env).find((k) => k.toUpperCase() === "PATH") ?? "PATH";
		const prev = stripBin(String(env[key] ?? ""), this.#bin);
		return { ...env, OMP_MCP_SOCK: this.#sock, [key]: prev ? `${this.#bin}${path.delimiter}${prev}` : this.#bin };
	}

	entries(): BridgedEntry[] {
		const out: BridgedEntry[] = [];
		const seen = new Set<string>();
		for (const tool of this.#host.tools()) {
			const entry = routeTool(tool, this.#skip, this.#host.schemaOf);
			if (!entry || seen.has(entry.name)) continue;
			seen.add(entry.name);
			out.push(entry);
		}
		return out.sort((a, b) => displayCmd(a).localeCompare(displayCmd(b)));
	}

	shimNameFor(server: string): string | undefined {
		if (!server || server === "mcp" || !SHIM_RE.test(server)) return undefined;
		return findExecutable(server, stripBin(String(process.env.PATH ?? ""), this.#bin)) ? undefined : server;
	}

	renderHint(): string {
		const skipHint = this.#host.skipHintNames?.() ?? new Set<string>();
		const grouped = new Map<string, { single: boolean; subs: string[] }>();
		for (const entry of this.entries()) {
			if (skipHint.has(entry.name)) continue;
			const cur = grouped.get(entry.server) ?? { single: entry.single, subs: [] };
			cur.subs.push(entry.sub);
			grouped.set(entry.server, cur);
		}
		if (grouped.size === 0) return "";
		const lines = [
			"## MCP Commands",
			"Live MCP/extension tools run inside `bash`: `<server> <tool> --flag val` (or `--json '{...}'` / stdin JSON). `mcp list [--json]`, `mcp describe <server.tool>`, `mcp call <server.tool>` reach every tool.",
		];
		for (const server of [...grouped.keys()].sort()) {
			const info = grouped.get(server)!;
			const cmd = this.shimNameFor(server) ?? `mcp call ${server}`;
			lines.push(info.single ? `- \`${cmd}\`` : `- \`${cmd}\`: ${info.subs.sort().join(", ")}`);
		}
		return lines.join("\n");
	}

	async sync(): Promise<void> {
		this.#ensurePaths();
		this.#bindSignals();
		fs.mkdirSync(this.#bin, { recursive: true, mode: 0o700 });
		this.#server ??= this.#listen();
		await this.#server;
		this.#writeShims(this.entries());
	}

	dispose(): void {
		const pending = this.#server;
		const active = this.#netServer;
		this.#server = undefined;
		this.#netServer = undefined;
		this.#shimKey = "";
		this.#writtenShims.clear();
		if (active) { try { active.close(); } catch {} }
		else if (pending) void pending.then((s) => s.close()).catch(() => undefined);
		if (this.#sock) { try { fs.rmSync(this.#sock, { force: true }); } catch {} }
		if (this.#dir) {
			try { fs.rmSync(this.#dir, { recursive: true, force: true }); } catch {}
			try { fs.rmdirSync(path.dirname(this.#dir)); } catch {}
		}
		if (this.#sock) { try { fs.rmdirSync(path.dirname(this.#sock)); } catch {} }
		this.#unbindSignals();
	}

	#ensurePaths(): void {
		if (this.#sessionKey) return;
		const id = sanitizeId(this.#host.sessionId());
		const runtimeDir = process.env.XDG_RUNTIME_DIR;
		const base = path.join(runtimeDir && fs.existsSync(runtimeDir) ? runtimeDir : os.tmpdir(), "omp");
		this.#sessionKey = id;
		this.#sock = path.join(base, `mcp-${id}.sock`);
		const short = (dir: string): string => path.join(dir, `mcp-${createHash("sha256").update(id).digest("hex").slice(0, 12)}.sock`);
		if (Buffer.byteLength(this.#sock) >= 80) this.#sock = short(base);
		if (Buffer.byteLength(this.#sock) >= 80) this.#sock = short(path.join(os.tmpdir(), `omp-${process.getuid?.() ?? 0}`));
		this.#dir = path.join(base, `mcp-${id}`);
		this.#bin = path.join(this.#dir, "bin");
	}

	#bindSignals(): void {
		if (this.#signalsBound) return;
		this.#signalsBound = true;
		process.on("exit", this.#onExit);
		process.on("SIGINT", this.#onSigint);
		process.on("SIGTERM", this.#onSigterm);
	}

	#unbindSignals(): void {
		if (!this.#signalsBound) return;
		this.#signalsBound = false;
		process.off("exit", this.#onExit);
		process.off("SIGINT", this.#onSigint);
		process.off("SIGTERM", this.#onSigterm);
	}

	#handleSignal(sig: "SIGINT" | "SIGTERM"): void {
		const solo = process.listenerCount(sig) <= 1;
		this.dispose();
		if (solo) process.kill(process.pid, sig);
	}

	async #listen(): Promise<net.Server> {
		fs.mkdirSync(path.dirname(this.#sock), { recursive: true, mode: 0o700 });
		try { fs.rmSync(this.#sock, { force: true }); } catch {}
		const server = net.createServer((socket) => {
			let buffer = "";
			socket.setEncoding("utf8");
			socket.on("error", () => socket.destroy());
			socket.on("data", (chunk: string) => {
				buffer += chunk;
				const end = buffer.indexOf("\n");
				if (end < 0) return;
				socket.removeAllListeners("data");
				void this.#handle(buffer.slice(0, end)).then((res) => {
					try { socket.end(`${JSON.stringify(res)}\n`); } catch {}
				});
			});
		});
		await new Promise<void>((resolve, reject) => {
			server.once("error", reject);
			server.listen(this.#sock, () => resolve());
		});
		fs.chmodSync(this.#sock, 0o600);
		this.#netServer = server;
		return server;
	}

	#writeShims(entries: BridgedEntry[]): void {
		const basePath = stripBin(String(process.env.PATH ?? ""), this.#bin);
		const runtime = findExecutable("bun", basePath) ?? findExecutable("node", basePath) ?? "/usr/bin/env bun";
		const names = [...new Set(entries.map((e) => e.server))].sort().map((s) => this.shimNameFor(s)).filter((n): n is string => Boolean(n));
		const key = `${runtime}\n${names.join("\n")}`;
		if (key === this.#shimKey && fs.existsSync(path.join(this.#bin, "mcp"))) return;
		fs.mkdirSync(this.#bin, { recursive: true, mode: 0o700 });
		const mcpPath = path.join(this.#bin, "mcp");
		fs.writeFileSync(mcpPath, mcpClientScript(runtime), { mode: 0o755 });
		fs.chmodSync(mcpPath, 0o755);
		const nextSet = new Set(names);
		for (const old of this.#writtenShims) {
			if (!nextSet.has(old)) { try { fs.rmSync(path.join(this.#bin, old), { force: true }); } catch {} }
		}
		for (const name of names) {
			const shimPath = path.join(this.#bin, name);
			fs.writeFileSync(shimPath, `#!/bin/sh\nexec ${quotePosix(mcpPath)} call ${quotePosix(name)} "$@"\n`, { mode: 0o755 });
			fs.chmodSync(shimPath, 0o755);
		}
		this.#writtenShims = nextSet;
		this.#shimKey = key;
	}

	async #handle(line: string): Promise<CliResult> {
		let req: any;
		try { req = JSON.parse(line); } catch { return done("", "mcp: malformed request\n", 2); }
		if (!isRecord(req) || req.v !== MCP_CLI_WIRE_VERSION || (!Array.isArray(req.argv) && typeof req.op !== "string")) {
			return done("", `mcp: wire version ${MCP_CLI_WIRE_VERSION} required\n`, 2);
		}
		const rawArgv = Array.isArray(req.argv) ? req.argv.map(String) : [];
		const argv = typeof req.op === "string" && rawArgv[0] !== req.op ? [req.op, ...rawArgv] : rawArgv;
		const [op, ...rest] = argv;
		const entries = this.entries();
		if (op === "list") return listing(entries, rest);
		if (op !== "describe" && op !== "call") return done("", `mcp: unknown command: ${op}\n`, 2);
		const resolved = resolveEntry(entries, rest);
		if (!("entry" in resolved)) return resolved;
		const { entry, rest: toolArgs } = resolved;
		if (op === "describe") return done(renderDescribe(entry, true));
		let parsed: { ok: true; args: Record<string, unknown> } | { ok: false; result: CliResult };
		try {
			parsed = parseCallArgs(entry, toolArgs, typeof req.cwd === "string" ? req.cwd : process.cwd(), typeof req.stdin === "string" ? req.stdin : "");
		} catch (error) {
			return done("", `mcp: ${error instanceof Error ? error.message : String(error)}\n`, 2);
		}
		if (!parsed.ok) return parsed.result;
		try {
			return formatToolResult(await this.#host.call(entry.name, parsed.args));
		} catch (error) {
			return done("", `mcp: ${error instanceof Error ? error.message : String(error)}\n`, 1);
		}
	}
}
