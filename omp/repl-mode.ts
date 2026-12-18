import { chmodSync, closeSync, mkdirSync, openSync, writeSync } from "node:fs";
import { join } from "node:path";
const INLINE_LIMIT = 16384;
const HEAD_BYTES = Math.floor(INLINE_LIMIT * 0.6);
const TAIL_BYTES = Math.floor(INLINE_LIMIT * 0.3);
const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
const RUNNER = Symbol.for("omp.codemode.runner");
const PATCHED = Symbol.for("omp.codemode.patch");
const BRIDGE_SKIP = new Set(["read","write","edit","ast_grep","ast_edit","bash","grep","glob","find","ls","lsp","eval","codemode","debug","security_scan","checkpoint","rewind","ask","context_notes","new_context","resolve","reject","propose","report_issue"]);
type ContentPart = { type: "text"; text: string } | { type: "image"; data: string; mimeType: string };
type EvalResult = { content?: ContentPart[]; details?: Record<string, unknown>; isError?: boolean };
type CallTool = (name: string, params: Record<string, unknown>, options?: { signal?: AbortSignal }) => Promise<EvalResult>;
const normalizeLang = (value: unknown): "py" | "js" | undefined => {
	const text = String(value ?? "").trim().toLowerCase();
	return text === "py" || text === "python" ? "py" : text === "js" || text === "node" || text === "javascript" ? "js" : undefined;
};
const LANGUAGE = normalizeLang(process.env.OMP_REPL_MODE_LANG) ?? "py";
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
	let headEnd = Math.min(bytes.length, HEAD_BYTES);
	while (headEnd > 0 && (bytes[headEnd] & 0xc0) === 0x80) headEnd--;
	let tailStart = Math.max(0, bytes.length - TAIL_BYTES);
	while (tailStart < bytes.length && (bytes[tailStart] & 0xc0) === 0x80) tailStart++;
	const text = `${bytes.subarray(0, headEnd).toString("utf8")}\n...[omitted ${Math.max(0, tailStart - headEnd)} bytes]...\n${bytes.subarray(tailStart).toString("utf8")}`;
	return { text, spillPath: spill(bytes), totalBytes: bytes.length };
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
async function installCallTool(): Promise<void> {
	const api = (await import("@oh-my-pi/pi-coding-agent")) as any;
	const proto = api.ExtensionRunner?.prototype;
	if (!proto || proto[PATCHED]) return;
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
export default async function codemode(pi: any): Promise<void> {
	await installCallTool();
	let bootstrapped = false;
	let catalogKey = "";
	const language = normalizeLang(process.env.OMP_REPL_MODE_LANG) ?? LANGUAGE;
	const noBridge = process.env.OMP_REPL_MODE_NO_BRIDGE === "1";
	const pure = process.env.OMP_REPL_MODE_PURE !== "0";
	const syncActive = async () => {
		if (!pure) return;
		const active = pi.getActiveTools();
		if (active.length !== 1 || active[0] !== "codemode") await pi.setActiveTools(["codemode"]);
	};
	const runEval = async (ctx: any, code: string, timeoutSec: number, reset: boolean, signal?: AbortSignal): Promise<EvalResult> => {
		const callTool = ctx?.callTool as CallTool | undefined;
		if (typeof callTool !== "function") throw new Error("codemode: ctx.callTool unavailable");
		const params: Record<string, unknown> = { language, code, timeout: timeoutSec };
		if (reset) params.reset = true;
		return await callTool("eval", params, { signal });
	};
	const textOf = (result: EvalResult): string =>
		(result.content ?? []).filter((part): part is { type: "text"; text: string } => part.type === "text").map((part) => part.text).join("\n");
	const finish = (options: { ok: boolean; body: string; reset: boolean; started: number; images?: ContentPart[]; details?: Record<string, unknown> }) => {
		const clippedBody = clipped(options.body.replace(/\n$/, ""));
		const receipt: Record<string, unknown> = { ok: options.ok, exit_code: options.ok ? 0 : 1, duration_ms: Math.max(0, Math.round(performance.now() - options.started)), language, reset: options.reset };
		if (options.reset) receipt.reset_reason = "requested";
		if (clippedBody.spillPath) { receipt.spill_path = clippedBody.spillPath; receipt.total_bytes = clippedBody.totalBytes; }
		const footer = `[codemode ${JSON.stringify(receipt)}]`;
		const content: any[] = [{ type: "text", text: clippedBody.text ? `${clippedBody.text}\n${footer}` : footer }];
		if (options.images) content.push(...options.images);
		return { content, details: { ...(options.details || {}), ...receipt }, ...(options.ok ? {} : { isError: true }) };
	};
	const bridgeDoc = noBridge ? "" : " Bridge live tools with await tools.<name>(args) / await mcp.<name>(args), searchTools(query?), describeTool(name).";
	pi.registerTool({
		name: "codemode", label: "CodeMode",
		description: `Persistent ${language === "py" ? "Python" : "JavaScript"} REPL via omp eval; top-level await and declarations persist. Use stdlib for files/shell (${language === "py" ? "pathlib, os, subprocess, re, json" : "node:fs, node:child_process"}).${bridgeDoc} image(path) attaches an image. Pass reset:true to restart the kernel.`,
		parameters: pi.typebox.Type.Object({
			code: pi.typebox.Type.String({ description: "Source code to execute." }),
			timeout_sec: pi.typebox.Type.Optional(pi.typebox.Type.Number({ description: "Timeout seconds." })),
			reset: pi.typebox.Type.Optional(pi.typebox.Type.Boolean({ description: "Reset the kernel before running." })),
		}),
		loadMode: "essential", approval: "write",
		async execute(_callId: string, params: any, signal?: AbortSignal, _onUpdate?: any, ctx?: any) {
			const started = performance.now();
			const code = typeof params?.code === "string" ? params.code : "";
			const resetRequested = params?.reset === true;
			const timeoutSec = clampTimeout(params?.timeout_sec);
			const catalog = noBridge ? [] : catalogOf(pi);
			const allowed = noBridge ? [] : catalog.map((entry) => String(entry.name)).filter((name) => name && name !== "codemode");
			const previousActive = pi.getActiveTools();
			try {
				if (pure && !noBridge) await pi.setActiveTools(["codemode", ...allowed]);
				if (resetRequested) {
					const resetResult = await runEval(ctx, language === "py" ? "pass" : "0", timeoutSec, true, signal);
					bootstrapped = false; catalogKey = "";
					if (resetResult.isError) return finish({ ok: false, body: textOf(resetResult), reset: true, started, details: resetResult.details });
					if (!code.trim()) return finish({ ok: true, body: "codemode: reset", reset: true, started, details: resetResult.details });
				}
				if (!code.trim()) return finish({ ok: false, body: "codemode needs code", reset: false, started });
				const key = noBridge ? "no-bridge" : JSON.stringify(catalog);
				if (!bootstrapped || key !== catalogKey) {
					const bootstrapResult = await runEval(ctx, language === "py" ? pyBootstrap(catalog, noBridge) : jsBootstrap(catalog, noBridge), Math.max(30, timeoutSec), false, signal);
					if (bootstrapResult.isError) return finish({ ok: false, body: textOf(bootstrapResult), reset: resetRequested, started, details: bootstrapResult.details });
					bootstrapped = true; catalogKey = key;
				}
				const result = await runEval(ctx, code, timeoutSec, false, signal);
				const images = (result.content ?? []).filter((part): part is ContentPart => part.type === "image");
				return finish({ ok: result.isError !== true, body: textOf(result), reset: resetRequested, started, images, details: result.details });
			} catch (error) {
				return finish({ ok: false, body: `codemode: ${error instanceof Error ? error.message : String(error)}`, reset: resetRequested, started, details: { error: String(error) } });
			} finally {
				if (pure && !noBridge) {
					const still = pi.getActiveTools();
					if (still.length !== previousActive.length || still.some((name: string, index: number) => name !== previousActive[index])) await pi.setActiveTools(previousActive);
				}
			}
		},
	});
	pi.on("session_start", async () => { await syncActive(); });
	pi.on("before_agent_start", async () => { await syncActive(); return undefined; });
}
