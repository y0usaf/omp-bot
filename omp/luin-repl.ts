import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import {
	chmodSync,
	closeSync,
	mkdirSync,
	openSync,
	readFileSync,
	renameSync,
	statSync,
	unlinkSync,
	writeSync,
} from "node:fs";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const INLINE_LIMIT = 16384;
const HEAD_BYTES = Math.floor(INLINE_LIMIT * 0.6);
const TAIL_BYTES = Math.floor(INLINE_LIMIT * 0.3);
const DEFAULT_TIMEOUT_SEC = 120;
const MAX_TIMEOUT_SEC = 3600;
const MIN_TIMEOUT_SEC = 0.05;
const MEMORY_MB = 512;
const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
const WORKER_FILE = fileURLToPath(new URL("./luin-repl-worker.mjs", import.meta.url));

const SCHEMA = {
	type: "object",
	additionalProperties: false,
	required: ["code"],
	properties: {
		code: { type: "string", description: "Node.js code. Top-level await and declarations persist across calls." },
		timeout_sec: { type: "number", description: "Timeout seconds." },
		reset: { type: "boolean", description: "Reset the worker before running." },
		mcp_grants: { type: "array", items: { type: "string" }, description: "SERVER:TOOLGLOB[:call] rules." },
	},
};

const CHEAT_SHEET = `[luin_repl single-tool mode] Only luin_repl exists. Persistent Node.js v24 REPL inside luin shell (Landlock, 512 MiB cap). Top-level await and const/let/var/function persist across calls.
files: node:fs (fs/promises), child_process, path, etc. run via await import("node:fs")
helpers: searchTools(query?), describeTool(server, tool?), tools.<server>(args), tools.call(server, tool, args), luin.eval("(luin-expr)"), image(path)
reset: pass reset:true (or OOM/crash/timeout auto-resets) to start a fresh worker.
mcp: pass mcp_grants: ["SERVER:TOOLGLOB[:call]"]; calls route through mcpd.
Output >16KiB spills to spill_path.`;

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

function registryDir() {
	const runtime = process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid()}`;
	return join(runtime, "omp-luin-repl");
}

function spill(bytes) {
	const dir = registryDir();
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
	const footer = `[luin_repl ${JSON.stringify(receipt)}]`;
	return body ? `${body}\n${footer}` : footer;
}

function runCommand(argv, options = {}) {
	return new Promise(resolvePromise => {
		let child;
		try {
			child = spawn(argv[0], argv.slice(1), {
				cwd: options.cwd,
				env: options.env,
				stdio: ["ignore", "pipe", "pipe"],
				detached: true,
			});
		} catch (error) {
			resolvePromise({
				exitCode: 127,
				stdout: "",
				stderr: String(error?.message || error),
				timedOut: false,
			});
			return;
		}
		const out = [];
		const err = [];
		let done = false;
		let timedOut = false;
		const kill = () => {
			try {
				process.kill(-child.pid, "SIGKILL");
			} catch {}
			try {
				child.kill("SIGKILL");
			} catch {}
		};
		const finish = code => {
			if (done) return;
			done = true;
			clearTimeout(timer);
			resolvePromise({
				exitCode: timedOut ? 124 : typeof code === "number" ? code : 1,
				stdout: Buffer.concat(out).toString("utf8"),
				stderr: Buffer.concat(err).toString("utf8"),
				timedOut,
			});
		};
		const timer = setTimeout(() => {
			timedOut = true;
			kill();
			finish(124);
		}, options.timeoutMs || 5000);
		child.stdout.on("data", chunk => out.push(Buffer.from(chunk)));
		child.stderr.on("data", chunk => err.push(Buffer.from(chunk)));
		child.on("error", error => {
			err.push(Buffer.from(String(error?.message || error)));
			finish(127);
		});
		child.on("exit", code => finish(code));
	});
}

async function makeGrant(grants, timeoutMs, cwd) {
	const luinBin = findBin("luin");
	if (!luinBin) throw new Error("luin_repl: luin mcp unavailable for mcp_grants");
	const env = cleanEnv(withLuinPath(process.env.PATH || ""));
	const result = await runCommand(
		[luinBin, "mcp", "_grant", "--ttl-ms", String(timeoutMs + 5000), "--rule", ...grants],
		{ cwd, env, timeoutMs: 5000 },
	);
	const grantId = result.stdout.trim();
	if (result.exitCode !== 0 || result.timedOut || !grantId) {
		const detail = result.stderr.trim() || result.stdout.trim() || "grant failed";
		throw new Error(`luin_repl: mcp grant failed: ${detail}`);
	}
	return grantId;
}

async function endGrant(grantId, cwd) {
	if (!grantId) return;
	const luinBin = findBin("luin");
	if (!luinBin) return;
	const env = cleanEnv(withLuinPath(process.env.PATH || ""));
	await runCommand([luinBin, "mcp", "_grant-end", grantId], { cwd, env, timeoutMs: 2000 }).catch(() => {});
}

export default function luinRepl(pi) {
	pi.setLabel?.("Luin REPL");
	let worker = null;
	let nextId = 1;

	const killGroup = target => {
		if (!target) return;
		try {
			if (target.pid) process.kill(-target.pid, "SIGKILL");
		} catch {}
		try {
			target.child?.kill("SIGKILL");
		} catch {}
	};

	const failPending = (target, error) => {
		for (const entry of target.pending.values()) {
			try {
				entry.reject(error);
			} catch {}
		}
		target.pending.clear();
	};

	const detachWorker = (target, reason, error) => {
		if (!target || target.stopped) return;
		target.stopped = true;
		target.stopReason = reason;
		if (worker === target) worker = null;
		try {
			target.socket?.destroy();
		} catch {}
		try {
			target.server?.close();
		} catch {}
		try {
			if (target.socketPath) unlinkSync(target.socketPath);
		} catch {}
		if (error) failPending(target, error);
	};

	const stopWorker = async target => {
		if (!target) return;
		const tailErr = target.turnRaw ? target.turnRaw.err.join("") : target.bootErr.join("");
		const tailOut = target.turnRaw ? target.turnRaw.out.join("") : target.bootOut.join("");
		const error = new Error("luin_repl worker reset");
		error.reset = true;
		error.reason = "reset";
		error.worker_pid = target.pid;
		error.stderr = tailErr.slice(-4096);
		error.raw_stdout = tailOut;
		error.raw_stderr = tailErr;
		detachWorker(target, "reset", error);
		killGroup(target);
		if (target.exitPromise) {
			await Promise.race([
				target.exitPromise.then(() => true),
				new Promise(resolveTimeout => setTimeout(() => resolveTimeout(false), 2000)),
			]);
		}
	};

	const startWorker = async ({ grantId, cwd }) => {
		const dir = registryDir();
		mkdirSync(dir, { recursive: true, mode: 0o700 });
		chmodSync(dir, 0o700);
		const id = `${process.pid}-${Date.now()}-${randomBytes(4).toString("hex")}`;
		const socketPath = join(dir, `${id}.sock`);
		try {
			unlinkSync(socketPath);
		} catch {}
		let resolveConnect;
		let rejectConnect;
		const connected = new Promise((resolvePromise, rejectPromise) => {
			resolveConnect = resolvePromise;
			rejectConnect = rejectPromise;
		});
		const target = {
			id,
			pid: 0,
			child: null,
			server: null,
			socket: null,
			socketPath,
			session: `omp-repl-${id}`,
			pending: new Map(),
			stopped: false,
			exited: false,
			ready: false,
			turnRaw: null,
			bootOut: [],
			bootErr: [],
			exitPromise: null,
		};
		const server = createServer(socket => {
			if (target.socket) {
				try {
					socket.destroy();
				} catch {}
				return;
			}
			target.socket = socket;
			socket.setEncoding?.("utf8");
			let buffer = "";
			socket.on("data", chunk => {
				buffer += chunk;
				let index;
				while ((index = buffer.indexOf("\n")) >= 0) {
					const line = buffer.slice(0, index);
					buffer = buffer.slice(index + 1);
					if (!line.trim()) continue;
					let message;
					try {
						message = JSON.parse(line);
					} catch {
						continue;
					}
					const entry = target.pending.get(message?.id);
					if (!entry) continue;
					entry.resolve(message);
				}
			});
			socket.on("error", () => {});
			socket.on("close", () => {
				if (target.stopped) return;
				setTimeout(() => {
					if (target.stopped || target.exited) return;
					const tail = (target.turnRaw ? target.turnRaw.err.join("") : "") || target.bootErr.join("");
					const oom = /heap out of memory|Allocation failed|Reached heap limit/i.test(tail);
					const reason = oom ? "oom" : "worker_connection_lost";
					const error = new Error(
						oom
							? "luin_repl worker ran out of memory (512 MiB heap limit)"
							: "luin_repl worker connection lost",
					);
					error.reset = true;
					error.reason = reason;
					error.worker_pid = target.pid;
					error.stderr = tail.slice(-4096);
					error.raw_stdout = target.turnRaw ? target.turnRaw.out.join("") : "";
					error.raw_stderr = tail;
					detachWorker(target, reason, error);
					killGroup(target);
				}, 25);
			});
			target.ready = true;
			resolveConnect();
		});
		server.on("error", error => {
			if (!target.ready) {
				try {
					rejectConnect(error);
				} catch {}
			}
		});
		target.server = server;
		try {
			await new Promise((resolvePromise, rejectPromise) => {
				server.once("error", rejectPromise);
				server.listen(socketPath, resolvePromise);
			});
		} catch (error) {
			try {
				server.close();
			} catch {}
			try {
				unlinkSync(socketPath);
			} catch {}
			throw error;
		}
		try {
			chmodSync(socketPath, 0o600);
		} catch {}
		const luinBin = findBin("luin") || "luin";
		const env = cleanEnv(withLuinPath(process.env.PATH || ""));
		if (grantId) env.LUIN_MCP_SESSION = grantId;
		const args = ["shell", "--session", target.session];
		if (grantId) args.push("--env", `LUIN_MCP_SESSION=${grantId}`);
		if (cwd) args.push("--cwd", cwd);
		args.push("--landlock-ro", dirname(WORKER_FILE));
		const rwPaths = new Set([dir]);
		if (cwd) rwPaths.add(cwd);
		for (const path of rwPaths) {
			try {
				if (statSync(path).isDirectory()) args.push("--landlock-rw", path);
			} catch {}
		}
		args.push("--", "node", `--max-old-space-size=${MEMORY_MB}`, WORKER_FILE, socketPath);
		let child;
		try {
			child = spawn(luinBin, args, {
				cwd,
				env,
				stdio: ["ignore", "pipe", "pipe"],
				detached: true,
			});
		} catch (error) {
			detachWorker(target, "spawn_failed", error);
			try {
				server.close();
			} catch {}
			try {
				unlinkSync(socketPath);
			} catch {}
			throw error;
		}
		target.child = child;
		target.pid = child.pid || 0;
		child.stdout.on("data", chunk => {
			const text = Buffer.from(chunk).toString("utf8");
			if (target.turnRaw) target.turnRaw.out.push(text);
			else target.bootOut.push(text);
		});
		child.stderr.on("data", chunk => {
			const text = Buffer.from(chunk).toString("utf8");
			if (target.turnRaw) target.turnRaw.err.push(text);
			else target.bootErr.push(text);
		});
		let resolveExit;
		target.exitPromise = new Promise(resolvePromise => {
			resolveExit = resolvePromise;
		});
		const handleExit = (code, signal, spawnError) => {
			if (target.exited) return;
			target.exited = true;
			resolveExit({ code, signal, error: spawnError });
			if (target.stopped) return;
			const tail = (target.turnRaw ? target.turnRaw.err.join("") : "") || target.bootErr.join("");
			const oom = /heap out of memory|Allocation failed|Reached heap limit/i.test(tail);
			const reason = oom
				? "oom"
				: spawnError
					? "spawn_failed"
					: signal
						? `signal_${signal}`
						: `exit_${code}`;
			const error = new Error(
				oom
					? "luin_repl worker ran out of memory (512 MiB heap limit)"
					: `luin_repl worker exited (${signal ? `signal ${signal}` : `code ${code}`})`,
			);
			error.reset = true;
			error.reason = reason;
			error.worker_pid = target.pid;
			error.exit_code = code;
			error.signal = signal;
			error.stderr = tail.slice(-4096);
			error.raw_stdout = target.turnRaw ? target.turnRaw.out.join("") : "";
			error.raw_stderr = tail;
			if (!target.ready) {
				try {
					rejectConnect(error);
				} catch {}
			}
			detachWorker(target, reason, error);
			killGroup(target);
		};
		child.once("exit", (code, signal) => handleExit(code, signal, null));
		child.once("error", error => handleExit(127, null, error));
		const connectTimer = setTimeout(() => {
			const error = new Error("luin_repl worker failed to start");
			error.reset = true;
			error.reason = "connect_timeout";
			error.worker_pid = target.pid;
			try {
				rejectConnect(error);
			} catch {}
			detachWorker(target, "connect_timeout", error);
			killGroup(target);
		}, 10000);
		try {
			await connected;
		} catch (error) {
			clearTimeout(connectTimer);
			detachWorker(target, error?.reason || "start_failed", error);
			killGroup(target);
			throw error;
		}
		clearTimeout(connectTimer);
		if (target.stopped) {
			const error = new Error("luin_repl worker stopped during startup");
			error.reset = true;
			error.reason = target.stopReason || "start_failed";
			throw error;
		}
		return target;
	};

	const sendRequest = (target, code, grantId, timeoutMs, signal) => {
		const id = nextId++;
		const request = { id, code, mcp_session: grantId || "" };
		return new Promise((resolvePromise, rejectPromise) => {
			let timer;
			let abortHandler;
			let settled = false;
			const cleanup = () => {
				if (timer) clearTimeout(timer);
				if (signal && abortHandler) signal.removeEventListener("abort", abortHandler);
			};
			const settle = (fn, value) => {
				if (settled) return;
				settled = true;
				target.pending.delete(id);
				cleanup();
				fn(value);
			};
			const fail = (error, reason) => {
				settle(rejectPromise, error);
				stopWorker(target).catch(() => {});
				target.stopReason = reason;
			};
			timer = setTimeout(() => {
				if (settled) return;
				const error = new Error(`luin_repl timed out after ${timeoutMs} ms`);
				error.reset = true;
				error.reason = "timeout";
				error.timed_out = true;
				error.worker_pid = target.pid;
				fail(error, "timeout");
			}, timeoutMs);
			abortHandler = () => {
				if (settled) return;
				const error = new Error("luin_repl aborted");
				error.reset = true;
				error.reason = "aborted";
				error.worker_pid = target.pid;
				fail(error, "aborted");
			};
			target.pending.set(id, {
				resolve: message => settle(resolvePromise, message),
				reject: error => settle(rejectPromise, error),
				timer,
			});
			if (signal) {
				if (signal.aborted) {
					abortHandler();
					return;
				}
				signal.addEventListener("abort", abortHandler, { once: true });
			}
			target.turnRaw = { out: [], err: [] };
			try {
				target.socket.write(`${JSON.stringify(request)}\n`);
			} catch (error) {
				const wrapped = new Error(`luin_repl worker write failed: ${error?.message || error}`);
				wrapped.reset = true;
				wrapped.reason = "write_failed";
				fail(wrapped, "write_failed");
			}
		}).then(
			message => {
				const rawOut = target.turnRaw ? target.turnRaw.out.join("") : "";
				const rawErr = target.turnRaw ? target.turnRaw.err.join("") : "";
				target.turnRaw = null;
				return { ...message, raw_stdout: rawOut, raw_stderr: rawErr };
			},
			error => {
				if (target.turnRaw) {
					error.raw_stdout = target.turnRaw.out.join("");
					error.raw_stderr = target.turnRaw.err.join("");
					target.turnRaw = null;
				}
				throw error;
			},
		);
	};

	const cleanupSync = () => {
		const target = worker;
		worker = null;
		if (!target) return;
		target.stopped = true;
		try {
			target.socket?.destroy();
		} catch {}
		try {
			target.server?.close();
		} catch {}
		try {
			if (target.socketPath) unlinkSync(target.socketPath);
		} catch {}
		killGroup(target);
	};

	process.once("exit", cleanupSync);
	pi.on?.("session_shutdown", cleanupSync);

	pi.registerTool({
		name: "luin_repl",
		label: "Luin REPL",
		description:
			"Run persistent Node.js v24 REPL code inside luin shell with top-level await, 512 MiB cap, spill, and mcpd/Luin helpers.",
		parameters: SCHEMA,
		loadMode: "essential",
		approval: "write",
		async execute(_callId, params, signal) {
			const started = performance.now();
			const code = typeof params?.code === "string" ? params.code : "";
			const resetRequested = params?.reset === true;
			const timeoutSec = clampNumber(params?.timeout_sec, MIN_TIMEOUT_SEC, MAX_TIMEOUT_SEC, DEFAULT_TIMEOUT_SEC);
			const timeoutMs = Math.max(50, Math.round(timeoutSec * 1000));
			const grants = Array.isArray(params?.mcp_grants) ? params.mcp_grants.map(String).filter(Boolean) : [];
			const cwd = process.cwd();

			const finish = ({
				ok,
				body,
				reset,
				resetReason,
				timedOut,
				workerPid,
				errorObj,
				images,
				extraReceipt,
			}) => {
				const bytes = Buffer.from(body || "", "utf8");
				const totalBytes = bytes.length;
				let spillPath;
				let inline = body || "";
				if (totalBytes > INLINE_LIMIT) {
					try {
						spillPath = spill(bytes);
					} catch (error) {
						inline = `${inline}\nluin_repl: spill failed: ${String(error?.message || error)}`;
					}
					if (spillPath) {
						const head = headSlice(bytes, HEAD_BYTES);
						const tail = tailSlice(bytes, TAIL_BYTES);
						const omitted = Math.max(0, tail.start - head.end);
						inline = `${head.text}\n...[omitted ${omitted} bytes]...\n${tail.text}`;
					}
				}
				const duration_ms = Math.max(0, Math.round(performance.now() - started));
				const receipt = {
					ok: !!ok,
					exit_code: ok ? 0 : 1,
					duration_ms,
					timed_out: !!timedOut,
					reset: !!reset,
				};
				if (resetReason) receipt.reset_reason = resetReason;
				if (workerPid) receipt.worker_pid = workerPid;
				if (spillPath) {
					receipt.spill_path = spillPath;
					receipt.total_bytes = totalBytes;
				}
				if (extraReceipt) Object.assign(receipt, extraReceipt);
				const content = [{ type: "text", text: receiptText(receipt, inline.replace(/\n$/, "")) }];
				if (Array.isArray(images)) {
					for (const descriptor of images) {
						try {
							const info = statSync(descriptor.path);
							if (info.isFile() && info.size > 0 && info.size <= MAX_IMAGE_BYTES) {
								const data = readFileSync(descriptor.path).toString("base64");
								content.push({ type: "image", data, mimeType: descriptor.mimeType });
							}
						} catch {}
					}
				}
				const details = { ...receipt };
				if (errorObj) details.error = errorObj;
				return { content, details };
			};

			const failure = (message, codeValue = 2) =>
				finish({
					ok: false,
					body: message,
					reset: false,
					extraReceipt: { exit_code: codeValue },
				});

			if (!code.trim() && !resetRequested) return failure("luin_repl needs code");

			let grantId = "";
			try {
				if (resetRequested) {
					await stopWorker(worker);
					worker = null;
				}
				if (grants.length) grantId = await makeGrant(grants, timeoutMs, cwd);
				let target = worker;
				if (!target) {
					target = await startWorker({ grantId, cwd });
					worker = target;
				}
				if (resetRequested && !code.trim()) {
					return finish({
						ok: true,
						body: "luin_repl: worker reset",
						reset: true,
						resetReason: "requested",
						workerPid: target.pid,
					});
				}
				let message;
				try {
					message = await sendRequest(target, code, grantId, timeoutMs, signal);
				} catch (error) {
					const reason = error?.reason || "worker_reset";
					const oom = reason === "oom" || /out of memory|heap limit/i.test(String(error?.stderr || error?.message || ""));
					let body;
					if (oom) body = "luin_repl: worker reset after 512 MiB out of memory; next call starts a fresh worker";
					else if (error?.timed_out) body = `luin_repl: worker timed out after ${timeoutMs} ms and was reset; next call starts a fresh worker`;
					else body = `luin_repl: worker reset (${reason}); next call starts a fresh worker`;
					return finish({
						ok: false,
						body,
						reset: true,
						resetReason: oom ? "oom" : reason,
						timedOut: !!error?.timed_out,
						workerPid: error?.worker_pid || target.pid,
						errorObj: { name: "WorkerReset", message: body },
						extraReceipt: { exit_code: 1 },
					});
				}
				const stdout = `${message.stdout || ""}${message.raw_stdout || ""}`;
				const stderr = `${message.stderr || ""}${message.raw_stderr || ""}`;
				const parts = [];
				if (stdout) parts.push(stdout.endsWith("\n") ? stdout : `${stdout}\n`);
				if (stderr) parts.push(stderr.endsWith("\n") ? stderr : `${stderr}\n`);
				if (message.ok) {
					const result = message.result == null ? "" : String(message.result);
					if (result !== "") parts.push(result.endsWith("\n") ? result : `${result}\n`);
					return finish({
						ok: true,
						body: parts.join(""),
						reset: resetRequested,
						resetReason: resetRequested ? "requested" : undefined,
						timedOut: false,
						workerPid: target.pid,
						images: message.images,
					});
				}
				const errorObj = message.error || { name: "Error", message: "error" };
				parts.push(`${errorObj.name || "Error"}: ${errorObj.message || "error"}\n`);
				return finish({
					ok: false,
					body: parts.join(""),
					reset: resetRequested,
					resetReason: resetRequested ? "requested" : undefined,
					timedOut: false,
					workerPid: target.pid,
					errorObj: { name: errorObj.name || "Error", message: errorObj.message || "error" },
				});
			} catch (error) {
				const reason = error?.reason || "worker_reset";
				const body = `luin_repl: worker reset (${reason}); next call starts a fresh worker`;
				return finish({
					ok: false,
					body,
					reset: true,
					resetReason: reason,
					timedOut: !!error?.timed_out,
					workerPid: error?.worker_pid,
					errorObj: { name: error?.name || "WorkerReset", message: body },
				});
			} finally {
				if (grantId) await endGrant(grantId, cwd);
			}
		},
	});

	pi.on("before_agent_start", event => {
		const current = Array.isArray(event?.systemPrompt)
			? event.systemPrompt
			: typeof event?.systemPrompt === "string"
				? [event.systemPrompt]
				: [];
		if (current.some(part => typeof part === "string" && part.includes("[luin_repl single-tool mode]"))) {
			return { systemPrompt: current };
		}
		return { systemPrompt: [...current, CHEAT_SHEET] };
	});
}
