import { spawnSync } from "node:child_process";
import { closeSync, openSync, readSync, statSync } from "node:fs";
import net from "node:net";
import { extname, resolve } from "node:path";
import repl from "node:repl";
import { PassThrough } from "node:stream";
import util from "node:util";

const socketPath = process.argv[2];
if (!socketPath) {
	process.stderr.write("luin-repl-worker: missing socket path\n");
	process.exit(2);
}

const realStderrWrite = process.stderr.write.bind(process.stderr);
let capture = { out: [], err: [] };

const append = (kind, chunk) => {
	const text = typeof chunk === "string" ? chunk : Buffer.isBuffer(chunk) ? chunk.toString("utf8") : String(chunk);
	if (text) capture[kind].push(text);
};

process.stdout.write = (chunk, encoding, callback) => {
	append("out", chunk);
	if (typeof encoding === "function") encoding();
	else if (typeof callback === "function") callback();
	return true;
};

process.stderr.write = (chunk, encoding, callback) => {
	append("err", chunk);
	if (typeof encoding === "function") encoding();
	else if (typeof callback === "function") callback();
	return true;
};

const makeConsole = () => {
	const write = (kind, args) => append(kind, `${util.format(...args)}\n`);
	return {
		log: (...args) => write("out", args),
		info: (...args) => write("out", args),
		debug: (...args) => write("out", args),
		warn: (...args) => write("err", args),
		error: (...args) => write("err", args),
		dir: (value, options) => append("out", `${util.inspect(value, options)}\n`),
		table: value => append("out", `${util.inspect(value)}\n`),
		trace: (...args) => write("err", ["Trace", ...args]),
		assert: (ok, ...args) => {
			if (!ok) write("err", ["Assertion failed", ...args]);
		},
		group: (...args) => write("out", args),
		groupEnd: () => {},
		time: () => {},
		timeEnd: () => {},
		count: () => {},
		clear: () => {},
	};
};

const input = new PassThrough();
const output = new PassThrough();
const replServer = repl.start({ input, output, terminal: false, prompt: "", useGlobal: false });
const context = replServer.context;
context.console = makeConsole();

for (const name of [
	"process",
	"Buffer",
	"URL",
	"URLSearchParams",
	"TextEncoder",
	"TextDecoder",
	"setTimeout",
	"clearTimeout",
	"setInterval",
	"clearInterval",
	"setImmediate",
	"clearImmediate",
	"queueMicrotask",
	"structuredClone",
	"fetch",
	"crypto",
	"performance",
	"atob",
	"btoa",
	"AbortController",
	"AbortSignal",
	"Event",
	"EventTarget",
	"FormData",
	"Headers",
	"Request",
	"Response",
	"ReadableStream",
	"WritableStream",
	"TransformStream",
]) {
	if (!(name in context)) {
		try {
			context[name] = globalThis[name];
		} catch {}
	}
}

const LUIN = "/run/luin/booted/bin/luin";
const luinBin = () => {
	try {
		if (statSync(LUIN).isFile()) return LUIN;
	} catch {}
	return "luin";
};

const runLuin = (args, maxBuffer = 8 * 1024 * 1024) => {
	const result = spawnSync(luinBin(), args, {
		encoding: "utf8",
		env: { ...process.env },
		maxBuffer,
		timeout: 30000,
	});
	if (result.error) throw result.error;
	return result;
};

const parseMaybeJson = text => {
	const trimmed = String(text ?? "").trim();
	if (!trimmed) return "";
	try {
		return JSON.parse(trimmed);
	} catch {
		return trimmed;
	}
};

const searchTools = query => {
	const q = query == null ? "" : String(query).toLowerCase();
	const listed = runLuin(["mcp", "ls", "--json"]);
	if (listed.status !== 0) {
		throw new Error((listed.stderr || listed.stdout || "luin mcp ls failed").trim());
	}
	const data = JSON.parse(listed.stdout);
	const entries = [];
	for (const server of data.servers || []) {
		const name = server?.name;
		if (!name) continue;
		let added = false;
		if (server.allowed) {
			const toolsResult = runLuin(["mcp", "tools", name, "--json"]);
			if (toolsResult.status === 0) {
				try {
					const parsed = JSON.parse(toolsResult.stdout);
					const tools = Array.isArray(parsed.tools) ? parsed.tools : [];
					for (const tool of tools) {
						entries.push({
							server: name,
							name: tool.name,
							description: tool.description || "",
							allowed: true,
						});
						added = true;
					}
				} catch {}
			}
		}
		if (!added) entries.push({ server: name, name: null, description: "", allowed: !!server.allowed });
	}
	if (!q) return entries;
	return entries.filter(entry =>
		`${entry.server} ${entry.name ?? ""} ${entry.description}`.toLowerCase().includes(q),
	);
};

const describeTool = (server, tool) => {
	if (!server) throw new Error("describeTool needs a server");
	let toolName = tool ? String(tool) : "";
	if (!toolName) {
		const toolsResult = runLuin(["mcp", "tools", String(server), "--json"]);
		if (toolsResult.status !== 0) {
			throw new Error((toolsResult.stderr || toolsResult.stdout || "luin mcp tools failed").trim());
		}
		const parsed = JSON.parse(toolsResult.stdout);
		const tools = Array.isArray(parsed.tools) ? parsed.tools : [];
		if (tools.length === 1) toolName = tools[0].name;
		else if (tools.length > 1) {
			return {
				ok: true,
				server: String(server),
				tools: tools.map(entry => ({ name: entry.name, description: entry.description || "" })),
			};
		} else throw new Error(`no tools available for ${server}`);
	}
	const result = runLuin(["mcp", "schema", String(server), toolName, "--json"]);
	if (result.status !== 0) {
		throw new Error((result.stderr || result.stdout || "luin mcp schema failed").trim());
	}
	return parseMaybeJson(result.stdout);
};

const mcpCall = (server, tool, args) => {
	if (!server) throw new Error("mcp call needs a server");
	const toolName = tool ? String(tool) : String(server);
	const payload = args === undefined ? {} : args;
	const result = runLuin(
		["mcp", "call", String(server), toolName, "--json", JSON.stringify(payload), "--max-bytes", "262144"],
		4 * 1024 * 1024,
	);
	if (result.status !== 0) {
		const detail = (result.stderr || result.stdout || "").trim() || `luin mcp call failed (${result.status})`;
		throw new Error(detail);
	}
	return parseMaybeJson(result.stdout);
};

const tools = new Proxy(
	{ call: (server, tool, args) => mcpCall(server, tool, args) },
	{
		get(target, prop, receiver) {
			if (prop === "call") return target.call;
			if (typeof prop !== "string") return undefined;
			if (Object.prototype.hasOwnProperty.call(target, prop)) return Reflect.get(target, prop, receiver);
			return args => mcpCall(prop, prop, args);
		},
	},
);

const luinEval = expr => {
	const result = runLuin(["shell", "eval", String(expr)]);
	if (result.status !== 0) {
		const detail = (result.stderr || result.stdout || "").trim() || `luin shell eval failed (${result.status})`;
		throw new Error(detail);
	}
	return parseMaybeJson(result.stdout);
};

const IMAGE_TYPES = {
	".png": "image/png",
	".jpg": "image/jpeg",
	".jpeg": "image/jpeg",
	".gif": "image/gif",
	".webp": "image/webp",
	".bmp": "image/bmp",
};
const MAX_IMAGE_BYTES = 5 * 1024 * 1024;

const image = path => {
	if (typeof path !== "string" || !path.trim()) throw new Error("image needs a path");
	const full = resolve(process.cwd(), path);
	const ext = extname(full).toLowerCase();
	const mimeType = IMAGE_TYPES[ext];
	if (!mimeType) throw new Error(`unsupported image type: ${ext || path}`);
	let info;
	try {
		info = statSync(full);
	} catch (error) {
		throw new Error(`image not accessible: ${path}: ${error.message}`);
	}
	if (!info.isFile()) throw new Error(`image is not a file: ${path}`);
	if (info.size <= 0) throw new Error(`image is empty: ${path}`);
	if (info.size > MAX_IMAGE_BYTES) throw new Error(`image too large: ${info.size} > ${MAX_IMAGE_BYTES}`);
	const fd = openSync(full, "r");
	try {
		const head = Buffer.alloc(16);
		readSync(fd, head, 0, 16, 0);
	} finally {
		closeSync(fd);
	}
	return { type: "image", path: full, mimeType, bytes: info.size, size: info.size };
};

context.searchTools = searchTools;
context.describeTool = describeTool;
context.tools = tools;
context.luin = { eval: luinEval };
context.image = image;

const formatResult = value => {
	if (value === undefined) return undefined;
	if (typeof value === "string") return value;
	if (typeof value === "bigint") return `${value}n`;
	if (typeof value === "number" || typeof value === "boolean" || value === null) return String(value);
	return util.inspect(value, { depth: 4, maxArrayLength: 200, breakLength: Infinity, compact: true });
};

const collectImages = value => {
	const found = [];
	const add = item => {
		if (
			item &&
			typeof item === "object" &&
			item.type === "image" &&
			typeof item.path === "string" &&
			typeof item.mimeType === "string"
		) {
			found.push({ path: item.path, mimeType: item.mimeType, bytes: item.bytes });
		}
	};
	if (Array.isArray(value)) {
		for (const item of value) add(item);
	} else add(value);
	return found;
};

let pendingEval = null;

replServer._domain?.on("error", error => {
	if (pendingEval) {
		const rejectEval = pendingEval;
		pendingEval = null;
		rejectEval(error);
		return;
	}
	append("err", `${error?.stack || error}\n`);
});

const socket = net.connect(socketPath);
let socketBuffer = "";

const send = message => {
	try {
		socket.write(`${JSON.stringify(message)}\n`);
	} catch {}
};

const handleRequest = async line => {
	let request;
	try {
		request = JSON.parse(line);
	} catch {
		return;
	}
	const id = request.id;
	const code = typeof request.code === "string" ? request.code : "";
	if (request.mcp_session) process.env.LUIN_MCP_SESSION = String(request.mcp_session);
	else delete process.env.LUIN_MCP_SESSION;
	capture = { out: [], err: [] };
	const started = performance.now();
	const base = { id, pid: process.pid };
	try {
		const result = await new Promise((resolveEval, rejectEval) => {
			let finished = false;
			const doneResolve = value => {
				if (finished) return;
				finished = true;
				if (pendingEval === doneReject) pendingEval = null;
				resolveEval(value);
			};
			const doneReject = error => {
				if (finished) return;
				finished = true;
				if (pendingEval === doneReject) pendingEval = null;
				rejectEval(error);
			};
			pendingEval = doneReject;
			try {
				replServer.eval(code, replServer.context, "REPL", (error, value) => {
					if (error) doneReject(error);
					else doneResolve(value);
				});
			} catch (error) {
				doneReject(error);
			}
		});
		const stdout = capture.out.join("");
		const stderr = capture.err.join("");
		const formatted = formatResult(result);
		send({
			...base,
			ok: true,
			result: formatted === undefined ? null : formatted,
			stdout,
			stderr,
			images: collectImages(result),
			duration_ms: Math.round(performance.now() - started),
		});
	} catch (error) {
		const stdout = capture.out.join("");
		const stderr = capture.err.join("");
		send({
			...base,
			ok: false,
			stdout,
			stderr,
			error: {
				name: error?.name || "Error",
				message: error?.message || String(error),
				stack: typeof error?.stack === "string" ? error.stack : undefined,
			},
			duration_ms: Math.round(performance.now() - started),
		});
	}
};

socket.on("data", chunk => {
	socketBuffer += chunk.toString("utf8");
	let index;
	while ((index = socketBuffer.indexOf("\n")) >= 0) {
		const line = socketBuffer.slice(0, index);
		socketBuffer = socketBuffer.slice(index + 1);
		if (line.trim()) handleRequest(line);
	}
});

socket.on("error", error => {
	try {
		realStderrWrite(`luin-repl-worker: socket error: ${error.message}\n`);
	} catch {}
	process.exit(1);
});

socket.on("close", () => process.exit(0));
