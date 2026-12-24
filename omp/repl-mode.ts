import { spawn, spawnSync } from "node:child_process";
import { appendFileSync, chmodSync, closeSync, existsSync, mkdirSync, openSync, readdirSync, readFileSync, readlinkSync, statSync, writeSync } from "node:fs";
import { join } from "node:path";
import { MCPCliBridge } from "./cli-bridge.ts";
import { limited } from "./limit.ts";
import { withoutLocale } from "./locale.ts";
const INLINE_LIMIT = 9216;
const FOOTER_RESERVE = 768;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
const PIPES = '${BASH_VERSION:+${PIPESTATUS[*]/#/.};}';
const PIPES_PROBE = `if (eval 'true; [ "\${PIPESTATUS[*]/#/.}" = .0 ]') 2>/dev/null; then printf pipes; fi`;
const STATUS = /^:(-?\d+)(?:((?:\D?\.\d+)*);)?(\r?\n)?/;
const RUNNER = Symbol.for("omp.codemode.runner");
const PATCHED = Symbol.for("omp.codemode.patch");
const SESSION = Symbol.for("omp.codemode.session");
const SESSION_PATCHED = Symbol.for("omp.codemode.session.patch");
const CODE_MODE = Symbol.for("omp.codemode.tool");
const BRIDGE_SKIP = new Set(["read","write","edit","ast_grep","ast_edit","bash","grep","glob","find","ls","lsp","eval","py","debug","security_scan","checkpoint","rewind","ask","context_notes","new_context","resolve","reject","propose","report_issue"]);
type ContentPart = { type: "text"; text: string } | { type: "image"; data: string; mimeType: string };
type EvalResult = { content?: ContentPart[]; details?: Record<string, unknown>; isError?: boolean };
type CallTool = (name: string, params: Record<string, unknown>, options?: { signal?: AbortSignal }) => Promise<EvalResult>;
const normalizeLang = (value: unknown): "py" | "js" | "leash" | "luin-shell" | undefined => {
	const text = String(value ?? "").trim().toLowerCase();
	return text === "py" || text === "python" ? "py" : text === "js" || text === "node" || text === "javascript" ? "js" : text === "leash" || text === "lean-repl" || text === "leanrepl" ? "leash" : text === "luin-shell" || text === "luin" || text === "luinshell" ? "luin-shell" : undefined;
};
const LANGUAGE = normalizeLang(process.env.OMP_REPL_MODE_LANG) ?? "py";
const luinBin = (): string => {
	const configured = process.env.OMP_REPL_SHELL_BIN || process.env.OMP_REPL_LUIN_SHELL_BIN;
	if (configured && configured.trim()) return configured.trim();
	for (const candidate of ["/run/luin/booted/bin/leash", "/bin/leash", "/run/luin/booted/bin/lean-repl", "/bin/lean-repl", "/run/luin/booted/bin/luin-shell"]) {
		if (existsSync(candidate)) return candidate;
	}
	return "luin-shell";
};
const shellBackend = (): string => {
	const bin = luinBin();
	return bin === "leash" || bin.endsWith("/leash") ? "leash" : bin === "lean-repl" || bin.endsWith("/lean-repl") ? "lean-repl" : "luin-shell";
};
const clampTimeout = (value: unknown): number => { const n = typeof value === "number" ? value : Number(value); return Number.isFinite(n) ? Math.min(3600, Math.max(0.05, n)) : 120; };
function spill(bytes: Buffer): string {
	const dir = join(process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid?.() ?? 0}`, "omp-repl-mode");
	mkdirSync(dir, { recursive: true, mode: 0o700 }); chmodSync(dir, 0o700);
	const path = join(dir, `${Date.now()}-${process.pid}-${Math.random().toString(16).slice(2, 10)}.out`);
	const fd = openSync(path, "wx", 0o600);
	try { for (let offset = 0; offset < bytes.length; ) offset += writeSync(fd, bytes, offset, bytes.length - offset); } finally { closeSync(fd); }
	return path;
}
function clipped(body: string): { text: string; spillPath?: string; totalBytes?: number } {
	const bytes = Buffer.from(body, "utf8");
	if (bytes.length <= INLINE_LIMIT) return { text: body };
	const spillPath = spill(bytes);
	return { text: limited(body, INLINE_LIMIT - FOOTER_RESERVE, spillPath), spillPath, totalBytes: bytes.length };
}
function schemaOf(runner: any, name: string): Record<string, unknown> | undefined {
	const params = runner?.getRegisteredTool?.(name)?.definition?.parameters;
	if (!params) return undefined;
	try { return JSON.parse(JSON.stringify(typeof params.toJsonSchema === "function" ? params.toJsonSchema() : params)); } catch { return undefined; }
}
function catalogOf(pi: any): Record<string, unknown>[] {
	const runner = (globalThis as any)[RUNNER];
	return pi.getAllTools().filter((tool: any) => tool?.name && !BRIDGE_SKIP.has(tool.name))
		.sort((a: any, b: any) => String(a.name).localeCompare(String(b.name)))
		.map((tool: any) => {
			const schema = schemaOf(runner, tool.name);
			return { name: tool.name, description: tool.description || "", source: tool.sourceInfo?.source || "", ...(schema ? { parameters: schema, input_schema: schema } : {}) };
		});
}
function pyImageHelper(): string {
	return `import base64 as _cm64, os as _cmos
_cm_mime = lambda raw: "image/png" if raw[:8] == b"\\x89PNG\\r\\n\\x1a\\n" else "image/jpeg" if raw[:3] == b"\\xff\\xd8\\xff" else "image/gif" if raw[:6] in (b"GIF87a", b"GIF89a") else "image/webp" if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" else None
def image(path):
    p = _cmos.path.abspath(_cmos.path.expanduser(str(path)))
    try: raw = open(p, "rb").read()
    except OSError as exc: raise RuntimeError(f"image: {path} not accessible: {exc}")
    if len(raw) > ${MAX_IMAGE_BYTES}: raise ValueError(f"image: {path} too large ({len(raw)} bytes)")
    mime = _cm_mime(raw)
    if mime is None: raise ValueError(f"image: unsupported image type: {path}")
    __omp_emit_image({"mimeType": mime, "data": _cm64.b64encode(raw).decode(), "detail": "original"}); return {"path": p, "mimeType": mime, "bytes": len(raw)}
`;
}
function pyBootstrap(catalog: Record<string, unknown>[], noBridge: boolean): string {
	if (noBridge) return pyImageHelper();
	return `import json as _cmjson
_CMC = _cmjson.loads(${JSON.stringify(JSON.stringify(catalog))})
def _cm_find(name, tool=None):
    if name is None: return None
    keys = [f"{name}_{tool}", str(tool), str(name)] if tool is not None else [str(name)]
    hit = next((e for e in _CMC if e.get("name") in keys), None)
    if hit is None and tool is not None: hit = next((e for e in _CMC if e.get("name", "").startswith(str(name)) and str(tool) in e.get("name", "")), None)
    return hit or next((e for e in _CMC if e.get("name") == str(name) or e.get("name", "").endswith("__" + str(name))), None)
def searchTools(query=None):
    q = "" if query is None else str(query).lower(); return [{**{k: e.get(k, "") for k in ("name", "description", "source")}, "allowed": True} for e in _CMC if not q or q in (e.get("name", "") + " " + e.get("description", "")).lower()]
def describeTool(name=None, tool=None):
    if name is None: return _CMC
    e = _cm_find(name, tool)
    return e if e is not None else (_ for _ in ()).throw(KeyError(f"describeTool: unknown tool {name}"))
def _cm_call(name, args=None, **kw):
    if _cm_find(name) is None: raise KeyError(f"tool {name} is not bridged")
    payload = dict(args) if isinstance(args, dict) else ({} if args is None else {"args": args}); payload.update(kw)
    async def go(): return await tool[name](payload)
    return go()
class _CMTools:
    def __getattr__(self, name):
        if name == "call":
            def call(t, args=None, extra=None):
                if isinstance(args, str) and extra is not None: return _cm_call(f"{t}_{args}", extra)
                if isinstance(args, dict) and extra is not None: return _cm_call(t, extra)
                return _cm_call(t, args)
            return call
        return lambda args=None, **kw: _cm_call(name, args, **kw)
    __getitem__ = __getattr__
tools = _CMTools(); mcp = tools
` + pyImageHelper();
}
function jsImageHelper(): string {
	return `globalThis.__cmfs = await import("node:fs"); globalThis.__cmpath = await import("node:path");
globalThis.image = (file) => {
  const p = globalThis.__cmpath.resolve(String(file));
  let raw;
  try { raw = globalThis.__cmfs.readFileSync(p); } catch (e) { throw new Error("image: " + file + " not accessible: " + e.message); }
  if (raw.length > ${MAX_IMAGE_BYTES}) throw new Error("image: " + file + " too large (" + raw.length + " bytes)");
  const head = raw.subarray(0, 12).toString("latin1");
  const mime = head.startsWith("\\x89PNG\\r\\n\\x1a\\n") ? "image/png" : head.startsWith("\\xff\\xd8\\xff") ? "image/jpeg" : ["GIF87a", "GIF89a"].includes(head.slice(0, 6)) ? "image/gif" : head.slice(0, 4) === "RIFF" && head.slice(8, 12) === "WEBP" ? "image/webp" : null;
  if (!mime) throw new Error("image: unsupported image type: " + file);
  console.log({ type: "image", mimeType: mime, data: raw.toString("base64"), detail: "original" });
  return { path: p, mimeType: mime, bytes: raw.length };
};
`;
}
function jsBootstrap(catalog: Record<string, unknown>[], noBridge: boolean): string {
	if (noBridge) return jsImageHelper();
	return `globalThis.__cm_catalog = JSON.parse(${JSON.stringify(JSON.stringify(catalog))});
globalThis.__cm_find = (name, tool) => {
  if (name == null) return null;
  const keys = tool == null ? [String(name)] : [String(name) + "_" + String(tool), String(tool), String(name)];
  return globalThis.__cm_catalog.find((e) => keys.includes(e.name)) || (tool != null ? globalThis.__cm_catalog.find((e) => e.name.startsWith(String(name)) && e.name.includes(String(tool))) : null) || globalThis.__cm_catalog.find((e) => e.name === String(name) || e.name.endsWith("__" + String(name))) || null;
};
globalThis.__cm_call = async (name, args) => { if (!globalThis.__cm_find(name)) throw new Error("tool " + name + " is not bridged"); return await globalThis.__omp_call_tool__(name, args ?? {}); };
globalThis.tools = new Proxy({}, { get(_t, prop) { if (prop === "call") return async (name, args) => await globalThis.__cm_call(name, args ?? {}); return typeof prop === "string" ? async (args) => await globalThis.__cm_call(prop, args ?? {}) : undefined; } });
globalThis.mcp = globalThis.tools;
globalThis.searchTools = (query) => { const q = query == null ? "" : String(query).toLowerCase(); return globalThis.__cm_catalog.filter((e) => !q || (e.name + " " + (e.description || "")).toLowerCase().includes(q)).map((e) => ({ name: e.name, description: e.description || "", source: e.source || "", allowed: true })); };
globalThis.describeTool = (name, tool) => { if (name == null) return globalThis.__cm_catalog; const entry = globalThis.__cm_find(name, tool); if (!entry) throw new Error("describeTool: unknown tool " + name); return entry; };
` + jsImageHelper();
}
function luinImageBootstrap(sentinel: string): string {
	return `image() {
_omp_img_path="$1"
if [ -z "$_omp_img_path" ]; then printf '%s\\n' 'image: missing path' >&2; return 2; fi
_omp_img_json=$(python3 - "$_omp_img_path" <<'PY'
import json, os, sys
p = os.path.abspath(os.path.expanduser(sys.argv[1]))
try:
    st = os.stat(p)
    with open(p, "rb") as fh:
        head = fh.read(12)
except OSError as exc:
    print("image: " + sys.argv[1] + " not accessible: " + str(exc), file=sys.stderr)
    sys.exit(1)
if st.st_size > ${MAX_IMAGE_BYTES}:
    print("image: " + sys.argv[1] + " too large (" + str(st.st_size) + " bytes)", file=sys.stderr)
    sys.exit(1)
if head[:8] == b"\\x89PNG\\r\\n\\x1a\\n":
    mime = "image/png"
elif head[:3] == b"\\xff\\xd8\\xff":
    mime = "image/jpeg"
elif head[:6] in (b"GIF87a", b"GIF89a"):
    mime = "image/gif"
elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
    mime = "image/webp"
else:
    print("image: unsupported image type: " + sys.argv[1], file=sys.stderr)
    sys.exit(1)
print(json.dumps({"mimeType": mime, "path": p, "bytes": st.st_size}, separators=(",", ":")))
PY
) || return 1
printf '%s%s\\n' '${sentinel}' "$_omp_img_json"
}`;
}
function extractLuinImages(text: string, sentinel: string): { body: string; images: ContentPart[] } {
	const images: ContentPart[] = [];
	let body = "";
	let rest = text;
	while (true) {
		const idx = rest.indexOf(sentinel);
		if (idx < 0) {
			body += rest;
			break;
		}
		body += rest.slice(0, idx);
		const after = rest.slice(idx + sentinel.length);
		const nl = after.indexOf("\n");
		const line = nl < 0 ? after : after.slice(0, nl);
		let parsed: any = null;
		try { parsed = JSON.parse(line); } catch { parsed = null; }
		if (parsed && typeof parsed.mimeType === "string" && typeof parsed.data === "string") {
			images.push({ type: "image", mimeType: parsed.mimeType, data: parsed.data });
		} else if (parsed && typeof parsed.mimeType === "string" && typeof parsed.path === "string") {
			try {
				const st = statSync(parsed.path);
				if (st.size > MAX_IMAGE_BYTES) body += `image: ${parsed.path} too large (${st.size} bytes)\n`;
				else images.push({ type: "image", mimeType: parsed.mimeType, data: readFileSync(parsed.path).toString("base64") });
			} catch (error) {
				body += `image: ${parsed.path} not accessible: ${error instanceof Error ? error.message : String(error)}\n`;
			}
		} else body += rest.slice(idx, idx + sentinel.length) + line;
		rest = nl < 0 ? "" : after.slice(nl + 1);
	}
	return { body, images };
}
function luinLineParenDelta(text: string): number {
	let depth = 0;
	let quote = "";
	for (let i = 0; i < text.length; i++) {
		const ch = text[i];
		if (quote) {
			if (ch === "\\" && quote !== "'") i++;
			else if (ch === quote) quote = "";
			continue;
		}
		if (ch === '"' || ch === "'") quote = ch;
		else if (ch === "(") depth++;
		else if (ch === ")") depth--;
	}
	return depth;
}
function shellOnlyForCheck(code: string): { code: string; error?: string } {
	const lines = code.split("\n");
	const out: string[] = [];
	let luinDepth = 0;
	for (const line of lines) {
		if (luinDepth > 0) {
			luinDepth = Math.max(0, luinDepth + luinLineParenDelta(line));
			out.push("");
			continue;
		}
		if (line.trimStart().startsWith(",")) {
			luinDepth = Math.max(0, luinDepth + luinLineParenDelta(line));
			out.push("");
			continue;
		}
		out.push(line);
	}
	if (luinDepth > 0) return { code: out.join("\n"), error: `bash: syntax error: unexpected end of input` };
	return { code: out.join("\n") };
}
type ShellFrame = { kind: "shell" | "cmd" | "brace" | "double" | "single" | "backtick" | "ansic"; paren: number };
function shellBalanceError(code: string): string | undefined {
	const stack: ShellFrame[] = [{ kind: "shell", paren: 0 }];
	let wordStart = true;
	let i = 0;
	while (i < code.length) {
		const ch = code[i];
		const frame = stack[stack.length - 1];
		if (frame.kind === "single") {
			if (ch === "'") stack.pop();
			i++;
			continue;
		}
		if (frame.kind === "ansic") {
			if (ch === "\\") { i += 2; continue; }
			if (ch === "'") stack.pop();
			i++;
			continue;
		}
		if (ch === "\\") {
			if (i + 1 >= code.length) return frame.kind === "double" ? `bash: syntax error: unterminated double quote` : frame.kind === "backtick" ? `bash: syntax error: unterminated backquote` : `bash: syntax error: unexpected end of input`;
			if (code[i + 1] === "\n" && i + 2 >= code.length) return `bash: syntax error: unexpected end of input`;
			i += 2;
			wordStart = false;
			continue;
		}
		if (frame.kind === "double") {
			if (ch === '"') { stack.pop(); i++; wordStart = false; continue; }
			if (ch === "`") { stack.push({ kind: "backtick", paren: 0 }); i++; continue; }
			if (ch === "$" && code[i + 1] === "(") { stack.push({ kind: "cmd", paren: 0 }); i += 2; wordStart = false; continue; }
			if (ch === "$" && code[i + 1] === "{") { stack.push({ kind: "brace", paren: 0 }); i += 2; wordStart = false; continue; }
			i++;
			continue;
		}
		if (frame.kind === "backtick") {
			if (ch === "`") { stack.pop(); i++; continue; }
			if (ch === "$" && code[i + 1] === "(") { stack.push({ kind: "cmd", paren: 0 }); i += 2; continue; }
			i++;
			continue;
		}
		if (frame.kind === "brace" && ch === "}") { stack.pop(); i++; wordStart = false; continue; }
		if (ch === "#" && wordStart) {
			while (i < code.length && code[i] !== "\n") i++;
			continue;
		}
		if (ch === "\n" || ch === " " || ch === "\t" || ch === "\r") { wordStart = true; i++; continue; }
		if (ch === "'") { stack.push({ kind: "single", paren: 0 }); i++; wordStart = false; continue; }
		if (ch === "$" && code[i + 1] === "'") { stack.push({ kind: "ansic", paren: 0 }); i += 2; wordStart = false; continue; }
		if (ch === '"') { stack.push({ kind: "double", paren: 0 }); i++; wordStart = false; continue; }
		if (ch === "`") { stack.push({ kind: "backtick", paren: 0 }); i++; wordStart = false; continue; }
		if (ch === "$" && code[i + 1] === "(") { stack.push({ kind: "cmd", paren: 0 }); i += 2; wordStart = false; continue; }
		if (ch === "$" && code[i + 1] === "{") { stack.push({ kind: "brace", paren: 0 }); i += 2; wordStart = false; continue; }
		if (ch === "(") { frame.paren++; i++; wordStart = false; continue; }
		if (ch === ")") {
			if (frame.kind === "cmd" && frame.paren === 0) stack.pop();
			else if (frame.paren > 0) frame.paren--;
			i++; wordStart = false; continue;
		}
		if (ch === ";" || ch === "|" || ch === "&" || ch === "<" || ch === ">") { wordStart = true; i++; continue; }
		wordStart = false;
		i++;
	}
	for (let n = stack.length - 1; n >= 0; n--) {
		const frame = stack[n];
		if (frame.kind === "single" || frame.kind === "ansic") return `bash: syntax error: unterminated single quote`;
		if (frame.kind === "double") return `bash: syntax error: unterminated double quote`;
		if (frame.kind === "backtick") return `bash: syntax error: unterminated backquote`;
		if (frame.kind === "cmd") return `bash: syntax error: unterminated command substitution`;
	}
	if (stack.some((frame) => frame.kind === "brace")) return `bash: syntax error: unterminated parameter expansion`;
	if (stack[stack.length - 1].paren > 0) return `bash: syntax error: unexpected end of input`;
	return undefined;
}
function luinSyntaxError(code: string): string | undefined {
	const stripped = shellOnlyForCheck(code);
	if (stripped.error) return stripped.error;
	if (!stripped.code.includes("<<")) {
		const balance = shellBalanceError(stripped.code);
		if (balance) return balance;
	}
	const bashCheck = shellBackend() === "leash" || existsSync("/run/luin/booted/bin/bash");
	const sh = (bashCheck ? ["/run/luin/booted/bin/bash", "/bin/bash", "/bin/sh"] : ["/bin/sh"]).find((candidate) => existsSync(candidate));
	if (!stripped.code.trim() || !sh) return undefined;
	const result = spawnSync(sh, ["-n", "-c", stripped.code], { encoding: "utf8", timeout: 1500 });
	if (result.error) return undefined;
	const stderr = String(result.stderr || "").trim();
	if (/here-document.*end-of-file/i.test(stderr)) return `bash: syntax error: unterminated here-document`;
	if (result.status === 0) return undefined;
	const lines = stderr.split("\n").map((line) => line.trim()).filter(Boolean);
	const first = lines.length ? lines[lines.length - 1] : "";
	if (/unexpected end of file/i.test(first)) return `bash: syntax error: unexpected end of input`;
	const cleaned = first.replace(/^.*?: -c: line \d+: /, "").replace(/^.*?: line \d+: /, "");
	return cleaned ? `bash: syntax error: ${cleaned}` : `bash: syntax error: unexpected end of input`;
}
async function installCallTool(): Promise<void> {
	const raw = (await import("@oh-my-pi/pi-coding-agent")) as any;
	const api = raw.ExtensionRunner || raw.AgentSession ? raw : raw.default ?? raw;
	const proto = api.ExtensionRunner?.prototype;
	if (proto && !proto[PATCHED]) {
		proto[PATCHED] = true;
		const original = proto.createContext;
		proto.createContext = function (this: any, ...args: any[]) {
			(globalThis as any)[RUNNER] = this;
			const ctx = original.apply(this, args);
			if (typeof ctx.callTool !== "function") {
				const delegation = args[1];
				Object.defineProperty(ctx, "callTool", { enumerable: true, configurable: true, value: async (name: string, params: Record<string, unknown>, options?: any) => await this.invokeNativeTool(name, params, { signal: options?.signal ?? delegation?.signal, onUpdate: options?.onUpdate ?? delegation?.onUpdate, callerContext: options?.callerContext ?? delegation?.context ?? ctx.toolContext }) });
			}
			return ctx;
		};
	}
	const sesProto = api.AgentSession?.prototype;
	if (sesProto && !sesProto[SESSION_PATCHED]) {
		sesProto[SESSION_PATCHED] = true;
		for (const key of ["getAllToolInfos", "setActiveToolsByName", "getActiveToolNames"]) {
			const fn = sesProto[key];
			if (typeof fn !== "function") continue;
			sesProto[key] = function (this: any, ...args: any[]) {
				(globalThis as any)[SESSION] = this;
				return fn.apply(this, args);
			};
		}
	}
}
export default async function codemode(pi: any): Promise<void> {
	await installCallTool();
	let bootstrapped = false;
	let catalogKey = "";
	const language = normalizeLang(process.env.OMP_REPL_MODE_LANG) ?? LANGUAGE;
	const luinLang = language === "luin-shell" || language === "leash";
	const toolName = luinLang ? "bash" : "py";
	const noBridge = process.env.OMP_REPL_MODE_NO_BRIDGE === "1";
	const pure = process.env.OMP_REPL_MODE_PURE !== "0";
	let session: any = null;
	let activeSignal: AbortSignal | undefined;
	let activeCtx: any = null;
	const captureSession = () => {
		const live = (globalThis as any)[SESSION];
		if (live && typeof live.getToolByName === "function") session = live;
		return session;
	};
	const cliBridge = luinLang && process.env.OMP_MCP_CLI_SHIMS !== "0"
		? new MCPCliBridge({
			sessionId: () => String((globalThis as any)[RUNNER]?.sessionManager?.getSessionId?.() || `${process.pid}-${Date.now().toString(36)}-${Math.random().toString(16).slice(2, 8)}`),
			tools: () => { const all = pi.getAllTools?.() ?? []; captureSession(); return all; },
			schemaOf: (tool) => schemaOf((globalThis as any)[RUNNER], tool.name),
			skipHintNames: () => new Set<string>(pi.getActiveTools?.() ?? []),
			call: async (name, args) => {
				const callId = `mcp-cli-${Date.now().toString(36)}-${Math.random().toString(16).slice(2, 6)}`;
				const wrapped = captureSession()?.getToolByName?.(name);
				const runner = (globalThis as any)[RUNNER];
				if (wrapped && typeof wrapped.execute === "function") {
					const base = activeCtx?.toolContext;
					const settings = base?.settings ?? wrapped.runner?.sessionSettings ?? runner?.sessionSettings;
					return await wrapped.execute(callId, args, activeSignal, undefined, base && settings ? { ...base, settings } : base);
				}
				const reg = runner?.getRegisteredTool?.(name);
				if (reg?.definition?.execute) {
					const regCtx = runner.createContext?.(undefined, { toolName: name, extensionPath: reg.extensionPath, context: activeCtx?.toolContext, signal: activeSignal }) ?? activeCtx;
					return await reg.definition.execute(callId, args, activeSignal, undefined, regCtx);
				}
				if (typeof activeCtx?.callTool === "function") return await activeCtx.callTool(name, args, { signal: activeSignal });
				throw new Error(`tool unavailable: ${name}`);
			},
		}, BRIDGE_SKIP)
		: null;
	let luinChild: any = null;
	let luinCall: any = null;
	let luinSerial = 0;
	let luinQueue: Promise<unknown> = Promise.resolve();
	let luinBootstrapped = false;
	let luinPipes = "";
	const luinImageSentinel = `__OMP_LUIN_IMAGE_${process.pid}_${Date.now().toString(36)}_${Math.random().toString(16).slice(2, 10)}__`;
	let luinCwd: string | undefined;
	const luinAside = new Set<any>();
	const stopLuin = (): void => {
		const proc = luinChild;
		luinChild = null;
		luinBootstrapped = false;
		luinCwd = undefined;
		if (proc) killLuin(proc);
	};
	const family = (root: number): number[] => {
		const kids = new Map<number, number[]>();
		const found = new Set([root]);
		for (const name of readdirSync("/proc")) {
			if (!/^\d+$/.test(name)) continue;
			try {
				const stat = readFileSync(`/proc/${name}/stat`, "utf8");
				const [, up, , session] = stat.slice(stat.lastIndexOf(")") + 2).split(" ").map(Number);
				kids.set(up, [...(kids.get(up) ?? []), Number(name)]);
				if (session === root) found.add(Number(name));
			} catch {}
		}
		for (const pid of found) for (const kid of kids.get(pid) ?? []) found.add(kid);
		return [...found];
	};
	const killFamily = (root: number): void => {
		const stopped = new Set<number>();
		for (let fresh = family(root); fresh.length; fresh = family(root).filter(pid => !stopped.has(pid)))
			for (const pid of fresh) {
				stopped.add(pid);
				try { process.kill(pid, "SIGSTOP"); } catch {}
			}
		for (const pid of stopped) try { process.kill(pid, "SIGKILL"); } catch {}
	};
	const killLuin = (proc: any): void => {
		if (process.platform === "linux" && proc.pid && proc.exitCode === null && proc.signalCode === null) try { killFamily(proc.pid); } catch {}
		try { proc.stdin.end(); } catch {}
		try {
			if (process.platform !== "win32" && proc.pid) process.kill(-proc.pid, "SIGKILL");
			else proc.kill("SIGKILL");
		} catch { try { proc.kill("SIGKILL"); } catch {} }
		try { proc.stdout.destroy(); } catch {}
		try { proc.stderr.destroy(); } catch {}
	};
	const withoutPipes = (call: any, text: string): string => text.replaceAll(`"$?${PIPES}"`, () => `"$?"`).split(call.marker).map((part, i) => i ? part.replace(/^([: ])\$?'?(-?\d+)(?:(?:\D|\\n)?\.\d+)*;'?/, "$1$2") : part).join(call.marker);
	const buildLuinBody = (call: any): { body: string; status: number | null; pipes?: number[] } => {
		const text = call.stdout;
		const idx = text.indexOf(call.marker);
		if (idx < 0) return { body: withoutPipes(call, call.events.map((event: any) => event.text).join("")), status: null };
		const tail = text.slice(idx + call.marker.length);
		const match = STATUS.exec(tail);
		const status = match ? Number(match[1]) : null;
		const markerEnd = idx + (match ? call.marker.length + match[0].length : 0);
		let outOffset = 0;
		let body = "";
		for (const event of call.events) {
			if (event.stream === "err") { body += event.text; continue; }
			const start = outOffset;
			const end = outOffset + event.text.length;
			outOffset = end;
			if (end <= idx || start >= markerEnd) { body += event.text; continue; }
			if (start < idx) body += event.text.slice(0, idx - start);
			if (end > markerEnd) body += event.text.slice(markerEnd - start);
		}
		body = withoutPipes(call, body);
		return { body: match ? body : body.replace(call.marker, ""), status, pipes: match?.[2]?.match(/\d+/g)?.map(Number) };
	};
	const resolveLuinCall = (call: any, result: any): void => {
		if (call.done) return;
		call.done = true;
		if (call.timer) clearTimeout(call.timer);
		if (call.drainTimer) clearTimeout(call.drainTimer);
		if (call.abort) call.abort();
		if (call.steer) call.steer();
		if (luinCall === call) luinCall = null;
		call.resolve(result);
	};
	const handleLuinOutput = (proc: any, stream: "out" | "err", text: string): void => {
		if (luinChild !== proc) return;
		const call = luinCall;
		if (!call || call.proc !== proc || call.done) return;
		call.events.push({ stream, text });
		if (stream !== "out") return;
		call.stdout += text;
		if (!call.drainTimer && call.stdout.includes(call.marker)) {
			call.drainTimer = setTimeout(() => {
				call.drainTimer = null;
				if (call.done) return;
				const info = buildLuinBody(call);
				resolveLuinCall(call, { body: info.body, exitCode: info.status, pipes: info.pipes, timedOut: false, died: false });
			}, 25);
		}
	};
	const handleLuinError = (proc: any, error: Error): void => {
		if (luinChild === proc) { luinChild = null; luinBootstrapped = false; }
		const call = luinCall;
		if (!call || call.proc !== proc || call.done) return;
		const info = buildLuinBody(call);
		resolveLuinCall(call, { body: info.body, exitCode: null, timedOut: false, died: true, error: `bash: ${error.message}` });
	};
	const handleLuinExit = (proc: any, code: number | null, signal: string | null): void => {
		if (luinChild === proc) { luinChild = null; luinBootstrapped = false; }
		const call = luinCall;
		if (!call || call.proc !== proc || call.done) return;
		const info = buildLuinBody(call);
		if (info.status !== null) {
			resolveLuinCall(call, { body: info.body, exitCode: info.status, pipes: info.pipes, timedOut: false, died: false });
			return;
		}
		const reason = signal ? `bash exited (${signal})` : code !== null ? `bash exited (code ${code})` : `bash exited`;
		resolveLuinCall(call, { body: info.body, exitCode: code, timedOut: false, died: true, error: reason });
	};
	const setLuinAside = (call: any, endsAt: number): void => {
		const proc = call.proc;
		if (call.done || luinChild !== proc) return;
		const path = spill(Buffer.from(buildLuinBody(call).body, "utf8"));
		let held = "";
		const end = (how: string): void => {
			if (!luinAside.delete(proc)) return;
			clearTimeout(timer);
			appendFileSync(path, held);
			killLuin(proc);
			pi.sendMessage({ customType: "bash-aside", content: `The command that was set aside for a user message has ended: ${how}. Its full output is in ${path}`, display: false, attribution: "agent" }, { deliverAs: "aside" });
		};
		const timer = setTimeout(() => end("timed out"), Math.max(1, endsAt - Date.now()));
		luinAside.add(proc);
		proc.stderr.on("data", (text: string) => appendFileSync(path, withoutPipes(call, text)));
		proc.stdout.on("data", (text: string) => {
			held += text;
			const at = held.indexOf(call.marker);
			if (at < 0) {
				appendFileSync(path, held.slice(0, -call.marker.length));
				held = held.slice(-call.marker.length);
				return;
			}
			const status = STATUS.exec(held.slice(at + call.marker.length));
			if (!status?.[3]) return;
			held = held.slice(0, at);
			end(`exit ${status[1]}`);
		});
		proc.on("exit", (code: number | null) => end(`shell exited (${code ?? "killed"})`));
		luinChild = null;
		luinBootstrapped = false;
		try { luinCwd = readlinkSync(`/proc/${proc.pid}/cwd`); } catch {}
		resolveLuinCall(call, { body: buildLuinBody(call).body, exitCode: null, timedOut: false, died: false, aside: path });
	};
	const ensureLuin = (): any => {
		if (luinChild && luinChild.exitCode === null) return luinChild;
		if (luinChild) stopLuin();
		const env = process.env.OMP_BOT_NAME || process.env.OMP_HELPER_DEPTH ? withoutLocale(process.env) : process.env;
		const proc = spawn(luinBin(), ["--repl"], { stdio: ["pipe", "pipe", "pipe"], env: cliBridge ? cliBridge.childEnv(env) : env, cwd: luinCwd && existsSync(luinCwd) ? luinCwd : process.cwd(), detached: process.platform !== "win32" });
		luinChild = proc;
		luinCwd = undefined;
		luinBootstrapped = false;
		proc.stdin.on("error", () => {});
		proc.stdout.setEncoding("utf8");
		proc.stderr.setEncoding("utf8");
		proc.stdout.on("data", (text: string) => handleLuinOutput(proc, "out", text));
		proc.stderr.on("data", (text: string) => handleLuinOutput(proc, "err", text));
		proc.on("error", (error: Error) => handleLuinError(proc, error));
		proc.on("exit", (code: number | null, signal: string | null) => handleLuinExit(proc, code, signal));
		return proc;
	};
	const runLuinOnce = (code: string, timeoutSec: number, signal?: AbortSignal, steering?: AbortSignal): Promise<any> => new Promise((resolve) => {
		let proc: any;
		try { proc = ensureLuin(); } catch (error) {
			resolve({ body: "", exitCode: null, timedOut: false, died: true, error: `bash: ${error instanceof Error ? error.message : String(error)}` });
			return;
		}
		const marker = `__OMP_LUIN_${process.pid}_${++luinSerial}_${Math.random().toString(16).slice(2, 10)}__`;
		const call: any = { marker, proc, stdout: "", events: [], done: false, timer: null, drainTimer: null, abort: null, resolve };
		luinCall = call;
		call.timer = setTimeout(() => {
			const info = buildLuinBody(call);
			resolveLuinCall(call, { body: info.body, exitCode: null, timedOut: true, died: false });
			stopLuin();
		}, Math.max(1, Math.round(timeoutSec * 1000)));
		if (signal) {
			const onAbort = () => {
				const info = buildLuinBody(call);
				resolveLuinCall(call, { body: info.body, exitCode: null, timedOut: false, died: true, error: "aborted" });
				stopLuin();
			};
			if (signal.aborted) {
				onAbort();
				return;
			}
			signal.addEventListener("abort", onAbort, { once: true });
			call.abort = () => signal.removeEventListener("abort", onAbort);
		}
		if (steering) {
			const endsAt = Date.now() + timeoutSec * 1000;
			let grace: ReturnType<typeof setTimeout> | undefined;
			const onSteer = () => {
				if (steering.reason === "user") grace = setTimeout(() => setLuinAside(call, endsAt), 1000);
			};
			call.steer = () => { clearTimeout(grace); steering.removeEventListener("abort", onSteer); };
			if (steering.aborted) onSteer();
			else steering.addEventListener("abort", onSteer, { once: true });
		}
		const payload = `${code.endsWith("\n") ? code : `${code}\n`}printf '%s:%s\\n' '${marker}' "$?${luinPipes}"\n`;
		try { proc.stdin.write(payload); } catch (error) {
			const info = buildLuinBody(call);
			resolveLuinCall(call, { body: info.body, exitCode: null, timedOut: false, died: true, error: `bash: ${error instanceof Error ? error.message : String(error)}` });
			stopLuin();
		}
	});
	function enqueueLuin<T>(fn: () => Promise<T>): Promise<T> {
		const next = luinQueue.then(fn, fn);
		luinQueue = next.then(() => undefined, () => undefined);
		return next;
	}
	const syncActive = async () => {
		if (!pure) return;
		const active = pi.getActiveTools();
		if (active.length !== 1 || active[0] !== toolName) await pi.setActiveTools([toolName]);
	};
	const runEval = async (ctx: any, code: string, timeoutSec: number, reset: boolean, signal?: AbortSignal): Promise<EvalResult> => {
		const callTool = ctx?.callTool as CallTool | undefined;
		if (typeof callTool !== "function") throw new Error("py: ctx.callTool unavailable");
		const params: Record<string, unknown> = { language, code, timeout: timeoutSec };
		if (reset) params.reset = true;
		return await callTool("eval", params, { signal });
	};
	const textOf = (result: EvalResult): string =>
		(result.content ?? []).filter((part): part is { type: "text"; text: string } => part.type === "text").map((part) => part.text).join("\n");
	const finish = async (options: { ok: boolean; body: string; reset: boolean; started: number; images?: ContentPart[]; details?: Record<string, unknown>; exitCode?: number; running?: string }) => {
		const clippedBody = clipped(options.body.replace(/\n$/, ""));
		const receipt: Record<string, unknown> = { ok: options.ok, exit_code: options.exitCode !== undefined ? options.exitCode : options.ok ? 0 : 1, duration_ms: Math.max(0, Math.round(performance.now() - options.started)), language: luinLang ? "bash" : language, reset: options.reset };
		if (options.running) Object.assign(receipt, { exit_code: null, running: options.running });
		if (options.reset) receipt.reset_reason = "requested";
		if (clippedBody.spillPath) {
			receipt.spill_path = clippedBody.spillPath;
			receipt.total_bytes = clippedBody.totalBytes;

		}
		const footer = `[${toolName} ${JSON.stringify(receipt)}]`;
		const content: any[] = [{ type: "text", text: clippedBody.text ? `${clippedBody.text}\n${footer}` : footer }];
		if (options.images) content.push(...options.images);
		return { content, details: { ...(options.details || {}), ...receipt }, ...(options.ok ? {} : { isError: true }) };
	};
	const bridgeDoc = noBridge ? "" : " Bridge live tools with await tools.<name>(args) / await mcp.<name>(args), searchTools(query?), describeTool(name).";
	pi.registerTool({
		name: toolName, label: luinLang ? "Bash" : "Python REPL",
		description: luinLang ? `Persistent bash shell. The working directory, environment variables and shell functions persist across calls; pass reset: true to restart. Standard Unix tools are available. \`image <path>\` attaches a local PNG, JPEG, WebP or GIF so you can see it. \`secret run NAME -- CMD\` runs CMD with $SECRET_NAME set and its value redacted from the output.${cliBridge ? " Other tools are commands in this shell: \`mcp list\` lists them (board, zoom, web_search, task, advise, ...), \`<tool> --help\` shows flags, and \`<tool> [subcommand] --flag val\` runs one, e.g. \`board read --id ID\`. A tool whose name is taken by a system command, like secret, runs as \`mcp call <tool> ...\`." : ""}` : `Persistent ${language === "py" ? "Python" : "JavaScript"} REPL via omp eval; top-level await and declarations persist. Use stdlib for files/shell (${language === "py" ? "pathlib, os, subprocess, re, json" : "node:fs, node:child_process"}).${bridgeDoc} image(path) attaches an image. Pass reset:true to restart the kernel.`,
		parameters: luinLang
			? pi.typebox.Type.Object({
				command: pi.typebox.Type.String({ description: "Shell command or snippet to execute." }),
				timeout_sec: pi.typebox.Type.Optional(pi.typebox.Type.Number({ description: "Timeout seconds." })),
				reset: pi.typebox.Type.Optional(pi.typebox.Type.Boolean({ description: "Restart the shell before running." })),
			})
			: pi.typebox.Type.Object({
				code: pi.typebox.Type.String({ description: "Source code to execute." }),
				timeout_sec: pi.typebox.Type.Optional(pi.typebox.Type.Number({ description: "Timeout seconds." })),
				reset: pi.typebox.Type.Optional(pi.typebox.Type.Boolean({ description: "Reset the kernel before running." })),
			}),
		loadMode: "essential", approval: "write",
		async execute(_callId: string, params: any, signal?: AbortSignal, _onUpdate?: any, ctx?: any) {
			const started = performance.now();
			const raw = luinLang ? params?.command : params?.code;
			const code = typeof raw === "string" ? raw : "";
			const resetRequested = params?.reset === true;
			const timeoutSec = clampTimeout(params?.timeout_sec);
			if (luinLang) {
				try {
					const run = await enqueueLuin(async () => {
						if (resetRequested) { stopLuin(); cliBridge?.dispose(); }
						if (!code.trim()) return null;
						const syntaxError = luinSyntaxError(code);
						if (syntaxError) return { body: syntaxError, exitCode: 2, timedOut: false, died: false, syntaxError: true };
						if (cliBridge) await cliBridge.sync();
						activeSignal = signal;
						activeCtx = ctx;
						try {
							if (!luinBootstrapped) {
								luinPipes = "";
								const boot = await runLuinOnce(`${luinImageBootstrap(luinImageSentinel)}; ${PIPES_PROBE}`, Math.max(30, timeoutSec), signal);
								if (boot.timedOut || boot.error || boot.died || boot.exitCode !== 0) {
									return { ...boot, error: boot.error || `bash: image bootstrap failed (exit ${boot.exitCode ?? "?"})${boot.body ? `: ${boot.body}` : ""}` };
								}
								luinPipes = boot.body.endsWith("pipes") ? PIPES : "";
								luinBootstrapped = true;
							}
							return await runLuinOnce(code, timeoutSec, signal, (ctx?.toolContext?.toolCall ?? ctx?.toolCall)?.steeringSignal);
						} finally {
							activeSignal = undefined;
							activeCtx = null;
						}
					});
					if (run === null) {
						if (resetRequested) return await finish({ ok: true, body: "bash: reset", reset: true, started, exitCode: 0, details: { backend: shellBackend() } });
						return await finish({ ok: false, body: "bash needs command", reset: false, started, exitCode: 1 });
					}
					let body = run.body;
					let images: ContentPart[] | undefined;
					if (!run.syntaxError) {
						const extracted = extractLuinImages(body, luinImageSentinel);
						body = extracted.body;
						if (extracted.images.length) images = extracted.images;
					}
					if (run.aside) {
						const note = `bash: the user wrote to you, so this command was set aside. It is still running, for at most ${timeoutSec}s in all; its output goes to ${run.aside} and you get a note when it ends. The next command starts a new shell in the same directory, without this one's variables and functions.`;
						return await finish({ ok: true, body: body ? `${body.replace(/\n$/, "")}\n${note}` : note, reset: resetRequested, started, images, running: run.aside });
					}
					if (run.timedOut) body = body ? `${body}\nbash: timed out after ${timeoutSec}s` : `bash: timed out after ${timeoutSec}s`;
					else if (run.error) body = body ? `${body}\n${run.error}` : run.error;
					const ok = !run.timedOut && !run.error && run.exitCode === 0;
					const exitCode = run.timedOut ? 124 : typeof run.exitCode === "number" ? run.exitCode : 1;
					return await finish({ ok, body, reset: resetRequested, started, images, exitCode, details: { backend: shellBackend(), timed_out: run.timedOut, died: run.died, ...(run.syntaxError ? { syntax_error: true } : {}), ...(run.exitCode !== null ? { shell_exit_code: run.exitCode } : {}), ...(run.pipes ? { pipe_exit_codes: run.pipes } : {}) } });
				} catch (error) {
					return await finish({ ok: false, body: `bash: ${error instanceof Error ? error.message : String(error)}`, reset: resetRequested, started });
				}
			}
			const catalog = noBridge ? [] : catalogOf(pi);
			const allowed = noBridge ? [] : catalog.map((entry) => String(entry.name)).filter((name) => name && name !== "py");
			const previousActive = pi.getActiveTools();
			try {
				if (pure && !noBridge) await pi.setActiveTools(["py", ...allowed]);
				if (resetRequested) {
					const resetResult = await runEval(ctx, language === "py" ? "pass" : "0", timeoutSec, true, signal);
					bootstrapped = false; catalogKey = "";
					if (resetResult.isError) return await finish({ ok: false, body: textOf(resetResult), reset: true, started, details: resetResult.details });
					if (!code.trim()) return await finish({ ok: true, body: "py: reset", reset: true, started, details: resetResult.details });
				}
				if (!code.trim()) return await finish({ ok: false, body: "py needs code", reset: false, started });
				const key = noBridge ? "no-bridge" : JSON.stringify(catalog);
				if (!bootstrapped || key !== catalogKey) {
					const bootstrapResult = await runEval(ctx, language === "py" ? pyBootstrap(catalog, noBridge) : jsBootstrap(catalog, noBridge), Math.max(30, timeoutSec), false, signal);
					if (bootstrapResult.isError) return await finish({ ok: false, body: textOf(bootstrapResult), reset: resetRequested, started, details: bootstrapResult.details });
					bootstrapped = true; catalogKey = key;
				}
				const result = await runEval(ctx, code, timeoutSec, false, signal);
				const images = (result.content ?? []).filter((part): part is ContentPart => part.type === "image");
				return await finish({ ok: result.isError !== true, body: textOf(result), reset: resetRequested, started, images, details: result.details });
			} catch (error) {
				return await finish({ ok: false, body: `py: ${error instanceof Error ? error.message : String(error)}`, reset: resetRequested, started, details: { error: String(error) } });
			} finally {
				if (pure && !noBridge) {
					const still = pi.getActiveTools();
					if (still.length !== previousActive.length || still.some((name: string, index: number) => name !== previousActive[index])) await pi.setActiveTools(previousActive);
				}
			}
		},
	});
	(globalThis as any)[CODE_MODE] = toolName;
	pi.on("session_start", async () => { await syncActive(); if (cliBridge) await cliBridge.sync(); });
	pi.on("session_switch", async () => { await syncActive(); if (cliBridge) await cliBridge.sync(); });
	pi.on("before_agent_start", async (event: any) => {
		await syncActive();
		if (!cliBridge) return undefined;
		await cliBridge.sync();
		const hint = cliBridge.renderHint();
		if (!hint) return undefined;
		if (Array.isArray(event?.systemPrompt)) return { systemPrompt: [...event.systemPrompt, hint] };
		if (typeof event?.systemPrompt === "string") return { systemPrompt: `${event.systemPrompt}\n\n${hint}` };
		return undefined;
	});
	pi.on("session_shutdown", async () => { stopLuin(); for (const proc of luinAside) killLuin(proc); luinAside.clear(); cliBridge?.dispose(); });
	process.once("exit", () => {
		cliBridge?.dispose();
		const proc = luinChild;
		if (!proc) return;
		try {
			if (process.platform !== "win32" && proc.pid) process.kill(-proc.pid, "SIGKILL");
			else proc.kill("SIGKILL");
		} catch {}
	});
}
