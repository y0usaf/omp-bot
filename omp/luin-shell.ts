import { randomBytes } from "node:crypto";
import { chmodSync, closeSync, mkdirSync, openSync, renameSync, statSync, writeSync } from "node:fs";
import { join, resolve } from "node:path";

const INLINE_LIMIT = 16384;
const HEAD_BYTES = Math.floor(INLINE_LIMIT * 0.6);
const TAIL_BYTES = Math.floor(INLINE_LIMIT * 0.3);
const DEFAULT_TIMEOUT_SEC = 120;
const MAX_TIMEOUT_SEC = 3600;
const MIN_TIMEOUT_SEC = 0.05;
const SESSION =
	String(process.env.OMP_LUIN_SHELL_SESSION || "").replace(/[^A-Za-z0-9_.-]/g, "").slice(0, 120) ||
	`omp-${process.pid}-${randomBytes(6).toString("hex")}`;

const SCHEMA = {
	type: "object",
	additionalProperties: false,
	required: ["command"],
	properties: {
		command: { type: "string", description: "Shell command." },
		cwd: { type: "string", description: "Working directory." },
		packages: { type: "array", items: { type: "string" }, description: "source#pkg refs." },
		pure: { type: "boolean", description: "Clean environment." },
		timeout_sec: { type: "number", description: "Timeout seconds." },
		landlock_ro: { type: "array", items: { type: "string" }, description: "Read-only paths." },
		landlock_rw: { type: "array", items: { type: "string" }, description: "Read-write paths." },
		mcp_grants: { type: "array", items: { type: "string" }, description: "SERVER:TOOLGLOB[:call] rules." },
	},
};

const CHEAT_SHEET = `[luin_shell single-tool mode] Only luin_shell exists. One persistent shell session: cd/export persist. Other tools are disabled.
files: luin shell read FILE [start end]; luin shell patch FILE --old A --new B; luin shell grep PAT [path]; ls/find/wc/jq
edit: patch or cat > f <<'EOF' ... EOF
eval: luin shell eval '(luin-expr)'
test: bun test; python3 -m unittest ...
mcp: luin mcp ls|tools SERVER|schema SERVER TOOL|call SERVER TOOL --arg k=v (prewired local tools; pass mcp_grants)
Output >16KiB spills to spill_path; use head/tail/grep to keep output small.`;

function findBin(name) {
	const dirs = String(process.env.PATH || "").split(":").filter(Boolean);
	if (!dirs.includes("/run/luin/booted/bin")) {
		try {
			if (statSync("/run/luin/booted/bin").isDirectory()) dirs.push("/run/luin/booted/bin");
		} catch {}
	}
	for (const dir of dirs) {
		const candidate = join(dir, name);
		try {
			const info = statSync(candidate);
			if (info.isFile() && (info.mode & 0o111) !== 0) return candidate;
		} catch {}
	}
	return undefined;
}

function withLuinPath(current) {
	const dirs = String(current || "").split(":").filter(Boolean);
	if (!dirs.includes("/run/luin/booted/bin")) {
		try {
			if (statSync("/run/luin/booted/bin").isDirectory()) dirs.push("/run/luin/booted/bin");
		} catch {}
	}
	return dirs.join(":");
}

function cleanEnv(basePath) {
	const env = {
		PATH: basePath,
		HOME: process.env.HOME || "",
		USER: process.env.USER || "",
		LOGNAME: process.env.LOGNAME || process.env.USER || "",
		LANG: process.env.LANG || "C.UTF-8",
		XDG_RUNTIME_DIR: process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid()}`,
	};
	if (process.env.XDG_CONFIG_HOME) env.XDG_CONFIG_HOME = process.env.XDG_CONFIG_HOME;
	return env;
}

function clampNumber(value, min, max, fallback) {
	const n = typeof value === "number" ? value : Number(value);
	if (!Number.isFinite(n)) return fallback;
	return Math.min(max, Math.max(min, n));
}

function spillDir() {
	const runtime = process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid()}`;
	return join(runtime, "luin", "shell-spill");
}

function spill(bytes) {
	const dir = spillDir();
	mkdirSync(dir, { recursive: true, mode: 0o700 });
	chmodSync(dir, 0o700);
	const leaf = `${Date.now()}-${process.pid}-${Math.random().toString(16).slice(2, 10)}.out`;
	const finalPath = join(dir, leaf);
	const tmpPath = join(dir, `.${leaf}.tmp`);
	const fd = openSync(tmpPath, "wx", 0o600);
	try {
		let offset = 0;
		while (offset < bytes.length) offset += writeSync(fd, bytes, offset, bytes.length - offset);
	} finally {
		closeSync(fd);
	}
	chmodSync(tmpPath, 0o600);
	renameSync(tmpPath, finalPath);
	return finalPath;
}

function headSlice(bytes, max) {
	let end = Math.min(bytes.length, max);
	while (end > 0 && (bytes[end] & 0xc0) === 0x80) end--;
	return { end, text: bytes.subarray(0, end).toString("utf8") };
}

function tailSlice(bytes, max) {
	let start = Math.max(0, bytes.length - max);
	while (start < bytes.length && (bytes[start] & 0xc0) === 0x80) start++;
	return { start, text: bytes.subarray(start).toString("utf8") };
}

function receiptText(receipt, body) {
	const footer = `[luin_shell ${JSON.stringify(receipt)}]`;
	return body ? `${body}\n${footer}` : footer;
}

async function capture(argv, options) {
	const setsid = findBin("setsid");
	const full = setsid ? [setsid, ...argv] : argv;
	const started = performance.now();
	let proc;
	try {
		proc = Bun.spawn(full, {
			cwd: options.cwd,
			env: options.env,
			stdin: "ignore",
			stdout: "pipe",
			stderr: "pipe",
		});
	} catch (error) {
		return {
			spawnError: error,
			stdout: Buffer.alloc(0),
			stderr: Buffer.from(String(error?.message || error)),
			exitCode: 127,
			timedOut: false,
			durationMs: Math.round(performance.now() - started),
		};
	}
	const outPromise = new Response(proc.stdout).bytes().then(bytes => Buffer.from(bytes)).catch(() => Buffer.alloc(0));
	const errPromise = new Response(proc.stderr).bytes().then(bytes => Buffer.from(bytes)).catch(() => Buffer.alloc(0));
	let timedOut = false;
	let killed = false;
	const kill = () => {
		if (killed) return;
		killed = true;
		if (setsid) {
			try {
				process.kill(-proc.pid, "SIGKILL");
			} catch {}
		}
		try {
			proc.kill("SIGKILL");
		} catch {}
	};
	const timer = setTimeout(() => {
		timedOut = true;
		kill();
	}, options.timeoutMs);
	const onAbort = () => kill();
	if (options.signal) {
		if (options.signal.aborted) kill();
		else options.signal.addEventListener("abort", onAbort, { once: true });
	}
	const exitCode = await proc.exited;
	clearTimeout(timer);
	if (options.signal) options.signal.removeEventListener("abort", onAbort);
	const [stdout, stderr] = await Promise.all([outPromise, errPromise]);
	const durationMs = Math.max(0, Math.round(performance.now() - started));
	return {
		stdout,
		stderr,
		exitCode: timedOut ? 124 : typeof exitCode === "number" ? exitCode : 1,
		timedOut,
		durationMs,
	};
}

export default function luinShell(pi) {
	pi.setLabel?.("Luin shell");
	pi.registerTool({
		name: "luin_shell",
		label: "Luin shell",
		description: "Run one shell command through luin shell/sh -c with bounded output, spill file, and receipt.",
		parameters: SCHEMA,
		loadMode: "essential",
		approval: "write",
		async execute(_callId, params, signal) {
			const command = typeof params?.command === "string" ? params.command : "";
			const started = performance.now();
			const resolvedPkgs = [];
			const fail = (code, message, timedOut = false) => {
				const duration_ms = Math.max(0, Math.round(performance.now() - started));
				const receipt = { exit_code: code, duration_ms, timed_out: timedOut, resolved_pkgs: resolvedPkgs };
				return { content: [{ type: "text", text: receiptText(receipt, message) }], details: receipt };
			};
			if (!command.trim()) return fail(2, "luin_shell needs a command");
			const cwd = params?.cwd ? resolve(process.cwd(), String(params.cwd)) : process.cwd();
			const timeoutSec = clampNumber(params?.timeout_sec, MIN_TIMEOUT_SEC, MAX_TIMEOUT_SEC, DEFAULT_TIMEOUT_SEC);
			const timeoutMs = Math.max(50, Math.round(timeoutSec * 1000));
			const refs = Array.isArray(params?.packages) ? params.packages.map(String).filter(Boolean) : [];
			const ro = Array.isArray(params?.landlock_ro) ? params.landlock_ro.map(String).filter(Boolean) : [];
			const rw = Array.isArray(params?.landlock_rw) ? params.landlock_rw.map(String).filter(Boolean) : [];
			const grants = Array.isArray(params?.mcp_grants) ? params.mcp_grants.map(String).filter(Boolean) : [];
			const luinBin = findBin("luin");
			const basePath = withLuinPath(process.env.PATH || "");
			const childEnv = params?.pure === true ? cleanEnv(basePath) : { ...process.env, PATH: basePath };
			if (ro.length) childEnv.LUIN_LANDLOCK_RO = ro.join(":");
			if (rw.length) childEnv.LUIN_LANDLOCK_RW = rw.join(":");
			let grantId = "";
			if (grants.length) {
				if (!luinBin) return fail(127, "luin_shell: luin mcp unavailable for mcp_grants");
				const grant = await capture([luinBin, "mcp", "_grant", "--ttl-ms", String(timeoutMs + 5000), "--rule", ...grants], {
					cwd,
					env: childEnv,
					timeoutMs: 5000,
					signal,
				});
				grantId = grant.stdout.toString("utf8").trim();
				if (grant.exitCode !== 0 || grant.timedOut || !grantId) {
					const detail = grant.stderr.toString("utf8").trim() || grant.stdout.toString("utf8").trim() || "grant failed";
					return fail(grant.exitCode || 1, `luin_shell: mcp grant failed: ${detail}`, grant.timedOut);
				}
				childEnv.LUIN_MCP_SESSION = grantId;
			}
			try {
				for (const ref of refs) {
					if (!luinBin) {
						resolvedPkgs.push(ref);
						continue;
					}
					const resolved = await capture([luinBin, "realise", ref], {
						cwd,
						env: childEnv,
						timeoutMs: Math.min(timeoutMs, 30000),
						signal,
					});
					const first = resolved.stdout.toString("utf8").trim().split("\n")[0]?.trim();
					resolvedPkgs.push(resolved.exitCode === 0 && first ? first : ref);
				}
				let argv = ["sh", "-c", command];
				let usedLuinShell = false;
				if (luinBin) {
					const shellArgs = [luinBin, "shell"];
					if (params?.pure !== true) {
						shellArgs.push("--session", SESSION, "--env", `LUIN_MCP_SESSION=${grantId}`);
						if (params?.cwd) shellArgs.push("--cwd", cwd);
					} else if (params?.cwd) {
						shellArgs.push("--cwd", cwd);
					}
					shellArgs.push(...refs, "--", "sh", "-c", command);
					argv = shellArgs;
					usedLuinShell = true;
				}
				let run = await capture(argv, { cwd, env: childEnv, timeoutMs, signal });
				if (usedLuinShell && run.spawnError) {
					run = await capture(["sh", "-c", command], { cwd, env: childEnv, timeoutMs, signal });
				}
				let stdout = run.stdout;
				let stderr = run.stderr;
				let exitCode = run.exitCode;
				let timedOut = run.timedOut;
				let durationMs = Math.max(0, Math.round(performance.now() - started));
				if (run.spawnError) {
					const detail = String(run.spawnError?.message || run.spawnError);
					stderr = Buffer.concat([Buffer.from(`luin_shell: ${detail}\n`), stderr]);
					exitCode = 127;
				}
				const combined = Buffer.concat([stdout, stderr]);
				const totalBytes = combined.length;
				let body = combined.toString("utf8");
				let spillPath;
				if (totalBytes > INLINE_LIMIT) {
					try {
						spillPath = spill(combined);
					} catch (error) {
						body = `${body}\nluin_shell: spill failed: ${String(error?.message || error)}`;
					}
					const head = headSlice(combined, HEAD_BYTES);
					const tail = tailSlice(combined, TAIL_BYTES);
					const omitted = Math.max(0, tail.start - head.end);
					body = `${head.text}\n...[omitted ${omitted} bytes]...\n${tail.text}`;
				}
				const receipt = { exit_code: exitCode, duration_ms: durationMs, timed_out: timedOut, resolved_pkgs: resolvedPkgs };
				if (spillPath) {
					receipt.spill_path = spillPath;
					receipt.total_bytes = totalBytes;
				}
				return { content: [{ type: "text", text: receiptText(receipt, body) }], details: receipt };
			} finally {
				if (grantId && luinBin) {
					await capture([luinBin, "mcp", "_grant-end", grantId], {
						cwd,
						env: childEnv,
						timeoutMs: 2000,
						signal: undefined,
					}).catch(() => {});
				}
			}
		},
	});
	pi.on("before_agent_start", event => {
		const current = Array.isArray(event?.systemPrompt)
			? event.systemPrompt
			: typeof event?.systemPrompt === "string"
				? [event.systemPrompt]
				: [];
		if (current.some(part => typeof part === "string" && part.includes("[luin_shell single-tool mode]"))) {
			return { systemPrompt: current };
		}
		return { systemPrompt: [...current, CHEAT_SHEET] };
	});
}
