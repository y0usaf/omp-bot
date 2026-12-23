import { type ChildProcess, spawn, spawnSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import {
	accessSync,
	appendFileSync,
	chmodSync,
	closeSync,
	copyFileSync,
	existsSync,
	lstatSync,
	mkdirSync,
	openSync,
	readdirSync,
	readFileSync,
	realpathSync,
	renameSync,
	rmSync,
	statSync,
	constants,
	writeFileSync,
	writeSync,
} from "node:fs";
import { createConnection, createServer } from "node:net";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { note } from "./wake-note.ts";
import { ROOT, STATE as RAW_STATE } from "./paths.ts";

type JobState =
	| "starting"
	| "running"
	| "done"
	| "failed"
	| "check_failed"
	| "timeout"
	| "killed"
	| "lost";

interface UsageSummary {
	turns: number;
	input: number;
	output: number;
	cache_read: number;
	cache_write: number;
	total_tokens: number;
	cost_usd: number;
	models: string[];
}

interface CheckReceipt {
	cmd: string;
	exit_code: number;
	rounds: number;
	artifact?: string;
	diff_lines?: number;
}

interface SpinInfo { detail: string; failures: number; identical: number; last_event?: string }

interface WorkerReceipt {
	name: string;
	swarm?: string;
	run_id: string;
	state: JobState;
	rc: string;
	started_at: string;
	finished_at: string;
	cwd: string;
	repo?: string;
	worktree?: string;
	worktree_cleaned?: boolean;
	base_sha?: string;
	head_sha?: string;
	dirty?: boolean;
	promotable: boolean;
	block_reasons: string[];
	touched?: string[];
	diff_stat?: string;
	check?: CheckReceipt;
	salvage_ref?: string;
	salvage_patch?: string;
	salvage_stat?: string;
	salvage_files?: string[];
	spin?: SpinInfo;
	score?: number | null;
	score_dir?: "min" | "max";
	score_cmd?: string;
	commit?: boolean;
	usage: UsageSummary;
	out: string;
	summary?: string;
}

interface JobBase {
	name: string;
	run_id: string;
	cwd: string;
	worktree: string;
	repo: string;
	base_sha?: string;
	swarm?: string;
	swarm_size?: number;
	read_only: boolean;
	depth?: number;
	parent_run_id?: string;
}

interface JobSpec extends JobBase {
	task: string;
	check: string;
	check_rounds: number;
	check_timeout: number;
	max_time: number;
	stall_timeout?: number;
	spin_limit?: number;
	max_diff_lines?: number;
	score_cmd?: string;
	score_dir?: "min" | "max";
	resume_from?: string;
}

interface JobStatus extends JobBase {
	state: JobState;
	started_at: string;
	finished_at: string;
	check_rounds: number;
	child_pid: string;
	rc: string;
	summary: string;
	task: string;
	usage?: UsageSummary;
	receipt?: string;
	last_event_at?: string;
	last_event?: string;
	legacy?: boolean;
	pid?: string;
}

const stepText = (text: string): string => (/[|\n]/.test(text) || !text.trim() || text.trim().length > 40 ? fail("say what it is doing in 1 to 40 characters on one line, without |") : text.trim());

const fail = (text: string): never => {
	console.error(`omp-bot-helper: ${text}`);
	process.exit(2);
};

const usage =
	"usage: omp-bot-helper [--bot NAME] start [FLAGS] NAME [TASK] | list [--json] | say NAME WHAT IT IS DOING | tail NAME | kill NAME | clean (NAME|--swarm ID) [--force] | prune | reap | watchdog [--all-bots] [--grace SEC] [--orphan-grace SEC] [--json] | daemon [--sock PATH] [--watchdog-sec SEC] | rank SWARM [--top N] [--json] | swarm --topic TOPIC --domain personal|work --max-tasks N [--idle-wait SEC] [--model MODEL] [--no-review] [START FLAGS]";

const rawArgs = process.argv.slice(2);
let cliBot = "";
const restArgs: string[] = [];
for (let i = 0; i < rawArgs.length; i++) {
	const a = rawArgs[i];
	if (restArgs.length === 0 && a === "--bot") {
		if (i + 1 >= rawArgs.length) fail("--bot requires a value");
		cliBot = rawArgs[++i];
		continue;
	}
	if (restArgs.length === 0 && a.startsWith("--bot=")) {
		cliBot = a.slice(6);
		continue;
	}
	restArgs.push(a);
}

const daemonOrAll = restArgs[0] === "daemon" || (restArgs[0] === "watchdog" && restArgs.includes("--all-bots"));
const bot = cliBot || process.env.OMP_BOT_NAME || (daemonOrAll ? "" : fail("only a bot can run helpers (OMP_BOT_NAME is unset and --bot not provided)"));
if (bot && (!/^[A-Za-z0-9._-]+$/.test(bot) || bot.startsWith("."))) fail(`bad bot name "${bot}"`);

const STATE = resolve(RAW_STATE);
const WORKSTREAMS = join(STATE, "workstreams.txt");
const dir = bot ? join(STATE, "bots", bot) : join(STATE, "bots");
const home = join(dir, "helper-jobs");
const swarmsDir = join(dir, "swarms");
const [cmd, ...cmdArgs] = restArgs;

const defaultSpinLimit = (() => {
	const n = Number.parseInt(process.env.OMP_HELPER_SPIN_LIMIT || "", 10);
	return Number.isFinite(n) && n >= 0 ? n : 6;
})();

const emptyUsage = (): UsageSummary => ({
	turns: 0,
	input: 0,
	output: 0,
	cache_read: 0,
	cache_write: 0,
	total_tokens: 0,
	cost_usd: 0,
	models: [],
});

const addAssistantUsage = (acc: UsageSummary, msg: unknown): boolean => {
	if (!msg || typeof msg !== "object") return false;
	const m = msg as Record<string, unknown>;
	if (m.role !== "assistant") return false;
	const u = m.usage as Record<string, unknown> | undefined;
	if (!u || typeof u !== "object") return false;
	const num = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : 0);
	const input = num(u.input);
	const output = num(u.output);
	const cacheRead = num(u.cacheRead);
	const cacheWrite = num(u.cacheWrite);
	const total = num(u.totalTokens) || input + output + cacheRead + cacheWrite;
	const costObj = u.cost as Record<string, unknown> | undefined;
	const cost =
		costObj && typeof costObj === "object"
			? num(costObj.total) || num(costObj.input) + num(costObj.output) + num(costObj.cacheRead) + num(costObj.cacheWrite)
			: 0;
	acc.turns += 1;
	acc.input += input;
	acc.output += output;
	acc.cache_read += cacheRead;
	acc.cache_write += cacheWrite;
	acc.total_tokens += total;
	acc.cost_usd = Number((acc.cost_usd + cost).toFixed(9));
	const provider = typeof m.provider === "string" ? m.provider : "";
	const model = typeof m.model === "string" ? m.model : "";
	const tag = provider && model ? `${provider}/${model}` : model || provider;
	if (tag && !acc.models.includes(tag)) acc.models.push(tag);
	return true;
};

const formatCost = (usd: number) => `$${usd.toFixed(6).replace(/0+$/, "").replace(/\.$/, "")}`;

const at = (n: string) => {
	if (!/^[A-Za-z0-9._-]+$/.test(n) || n.startsWith(".")) fail(`bad helper name "${n}"`);
	return join(home, n);
};

const sleep = (ms: number) => new Promise<void>(r => setTimeout(r, ms));
const whichBin = (bin: string): string | null => {
	const pathEnv = process.env.PATH || "";
	for (const d of pathEnv.split(":")) {
		if (!d) continue;
		const full = join(d, bin);
		try {
			accessSync(full, constants.X_OK);
			return full;
		} catch {}
	}
	return null;
};
const acquireLock = (lockPath: string): boolean => {
	for (let attempt = 0; attempt < 2; attempt++) {
		try {
			const fd = openSync(lockPath, constants.O_CREAT | constants.O_EXCL | constants.O_WRONLY, 0o644);
			try {
				writeSync(fd, `${identity(process.pid)}\n`);
			} finally {
				closeSync(fd);
			}
			return true;
		} catch (err) {
			const code = (err as NodeJS.ErrnoException)?.code;
			if (code !== "EEXIST") return false;
			const holder = read(lockPath);
			if (holder && liveId(holder) > 0) return false;
			try {
				rmSync(lockPath, { force: true });
			} catch {
				return false;
			}
		}
	}
	return false;
};
const defaultState = resolve(join(process.env.XDG_STATE_HOME || join(homedir(), ".local/state"), "omp-bot"));
const daemonSockPath = () => {
	if (process.env.OMP_HELPERD_SOCK) return process.env.OMP_HELPERD_SOCK;
	if (STATE !== defaultState) return "";
	return join(process.env.XDG_RUNTIME_DIR || "/tmp", "omp-bot", "helperd.sock");
};
const spawnViaDaemon = (
	sockPath: string,
	req: { bot: string; name: string; run_id: string; cwd: string; env: Record<string, string | undefined> },
): Promise<number> =>
	new Promise(resolvePid => {
		if (!sockPath || !existsSync(sockPath)) {
			resolvePid(0);
			return;
		}
		let done = false;
		const finish = (pid: number) => {
			if (done) return;
			done = true;
			resolvePid(pid);
		};
		const sock = createConnection(sockPath);
		const timer = setTimeout(() => {
			try {
				sock.destroy();
			} catch {}
			finish(0);
		}, 5000);
		let buf = "";
		sock.on("connect", () => {
			sock.write(`${JSON.stringify(req)}\n`);
		});
		sock.on("data", chunk => {
			buf += chunk.toString("utf8");
			const nl = buf.indexOf("\n");
			if (nl >= 0) {
				clearTimeout(timer);
				try {
					const parsed = JSON.parse(buf.slice(0, nl)) as { ok?: boolean; pid?: number };
					sock.end();
					finish(parsed.ok && typeof parsed.pid === "number" && parsed.pid > 0 ? parsed.pid : 0);
				} catch {
					sock.destroy();
					finish(0);
				}
			}
		});
		sock.on("error", () => {
			clearTimeout(timer);
			finish(0);
		});
		sock.on("close", () => {
			clearTimeout(timer);
			finish(0);
		});
	});
const spawnRunnerLocal = (botName: string, jobName: string, jobRunId: string, jobCwd: string, jobEnv: Record<string, string | undefined>) => {
	const jobDir = join(STATE, "bots", botName, "helper-jobs", jobName);
	const logFd = openSync(join(jobDir, "log"), "a");
	const idle = [
		["nice", "-n", "19"],
		["ionice", "-c", "3"],
	].flatMap(([bin, ...args]) => (whichBin(bin) ? [bin, ...args] : []));
	const argv = [...idle, process.execPath, resolve(process.argv[1]), "--bot", botName, "_run", jobName, jobRunId];
	const child = spawn(argv[0], argv.slice(1), {
		cwd: jobCwd,
		env: { ...jobEnv, OMP_BOT_STATE: STATE },
		detached: true,
		stdio: ["ignore", logFd, logFd],
	});
	closeSync(logFd);
	child.unref();
	return child.pid ?? 0;
};
const releaseLock = (lockPath: string) => {
	try {
		rmSync(lockPath, { force: true });
	} catch {}
};

const pathExists = (path: string) => {
	try {
		lstatSync(path);
		return true;
	} catch {
		return false;
	}
};
const readRaw = (path: string) => {
	try {
		return readFileSync(path, "utf8");
	} catch {
		return "";
	}
};
const read = (path: string) => readRaw(path).trim();
function readJson<T>(path: string): T | undefined {
	try {
		return JSON.parse(readRaw(path)) as T;
	} catch {
		return undefined;
	}
}
const writeViaFd = (target: string, content: string) => {
	const fd = openSync(target, constants.O_WRONLY | constants.O_CREAT | constants.O_TRUNC, 0o644);
	try {
		const buf = Buffer.from(content, "utf8");
		let off = 0;
		while (off < buf.length) {
			off += writeSync(fd, buf, off, buf.length - off);
		}
	} finally {
		closeSync(fd);
	}
};
const writeAtomic = (path: string, content: string) => {
	const tmp = `${path}.tmp.${process.pid}`;
	try {
		writeFileSync(tmp, content);
	} catch {
		try {
			writeViaFd(tmp, content);
		} catch {
			try {
				rmSync(tmp, { force: true });
			} catch {}
			writeViaFd(path, content);
			return;
		}
	}
	try {
		renameSync(tmp, path);
	} catch {
		try {
			rmSync(tmp, { force: true });
		} catch {}
		writeViaFd(path, content);
	}
};
const readStatus = (h: string) => readJson<JobStatus>(join(h, "status.json"));
const writeStatus = (h: string, st: JobStatus) => writeAtomic(join(h, "status.json"), `${JSON.stringify(st, null, 2)}\n`);
const isTerminal = (s: string) => s !== "starting" && s !== "running";

const boot = () => read("/proc/sys/kernel/random/boot_id");
const started = (pid: number) => {
	const stat = read(`/proc/${pid}/stat`);
	if (!stat) return "";
	const idx = stat.lastIndexOf(")");
	return idx >= 0 ? (stat.slice(idx + 2).split(" ")[19] ?? "") : "";
};
const identity = (pid: number) => `${pid} ${boot()} ${started(pid)}`;
const liveId = (idStr: string) => {
	if (!idStr) return 0;
	const [pid, id, start] = idStr.trim().split(" ");
	const n = Number(pid);
	return Number.isInteger(n) && n > 0 && !!id && id === boot() && !!start && start === started(n) ? n : 0;
};
const live = (h: string) => liveId(read(join(h, "pid")));
const liveChild = (h: string) => liveId(readStatus(h)?.child_pid || "");

const killSafe = (pid: number, sig: NodeJS.Signals) => {
	try {
		process.kill(pid, sig);
	} catch {}
};
const killGroupSafe = (pid: number, sig: NodeJS.Signals) => {
	try {
		process.kill(-pid, sig);
	} catch {
		killSafe(pid, sig);
	}
};
const sigkill = (pgid: number) => {
	const timer = setTimeout(() => killSafe(-pgid, "SIGKILL"), 2000);
	timer.unref();
	return timer;
};

const jobsIn = (botDir: string) => {
	const hd = join(botDir, "helper-jobs");
	return existsSync(hd)
		? readdirSync(hd, { withFileTypes: true })
				.filter(e => e.isDirectory())
				.map(e => e.name)
				.sort()
		: [];
};
const jobs = () => jobsIn(dir);

const writeSwarmStatus = (botDir: string) => {
	const hd = join(botDir, "helper-jobs");
	const active: { name: string; swarm: string; started_at: string; depth: number; pid: number }[] = [];
	const blocked: { name: string; swarm?: string; state: JobState; reasons: string[]; finished_at: string }[] = [];
	let running = 0, done = 0, blockedCount = 0;
	for (const n of jobsIn(botDir)) {
		const h = join(hd, n);
		const st = readStatus(h);
		if (!st) continue;
		if (!isTerminal(st.state)) {
			running += 1;
			active.push({ name: n, swarm: st.swarm || "", started_at: st.started_at || "", depth: st.depth ?? 0, pid: live(h) || liveChild(h) });
			continue;
		}
		const r = readJson<WorkerReceipt>(join(h, "receipt.json"));
		if (st.state === "done" && (!r || r.promotable !== false)) {
			done += 1;
			continue;
		}
		blockedCount += 1;
		const reasons = r?.block_reasons?.length ? r.block_reasons : r?.promotable === true ? [] : [`state=${st.state}`];
		blocked.push({ name: n, ...(st.swarm ? { swarm: st.swarm } : {}), state: st.state, reasons: reasons.length ? reasons : ["unverified"], finished_at: st.finished_at || "" });
	}
	blocked.sort((a, b) => (b.finished_at || "").localeCompare(a.finished_at || "") || a.name.localeCompare(b.name));
	writeAtomic(join(botDir, "swarm-status.json"), `${JSON.stringify({ v: 1, updated_at: new Date().toISOString(), active, recent_blocked: blocked.slice(0, 10), counts: { running, done, blocked: blockedCount } }, null, 2)}\n`);
};

const legacyStatus = (h: string, n: string): JobStatus => {
	const rc = read(join(h, "rc"));
	const st: JobState = rc ? rcState(rc) : live(h) ? "running" : "lost";
	return {
		name: n,
		state: st,
		run_id: "",
		started_at: "",
		finished_at: "",
		cwd: read(join(h, "cwd")),
		worktree: "",
		repo: "",
		read_only: false,
		check_rounds: 0,
		child_pid: "",
		rc,
		summary: "",
		task: read(join(h, "task")),
		legacy: true,
	};
};

const stateLabel = (h: string) => {
	const st = readStatus(h);
	if (st) {
		if (!isTerminal(st.state)) return live(h) ? "running" : "lost (no exit recorded; killed by a reboot or crash)";
		if (st.state === "done") return "done";
		if (st.state === "killed") return "stopped by kill";
		if (st.state === "lost") return "lost (killed by a reboot or crash before it finished)";
		if (st.state === "timeout") return "timed out";
		if (st.state === "check_failed") return "check failed";
		return `failed (exit ${st.rc || "1"})`;
	}
	const rc = read(join(h, "rc"));
	if (rc) return rc === "0" ? "done" : rc === "killed" ? "stopped by kill" : rc === "timeout" ? "timed out" : `failed (exit ${rc})`;
	return live(h) ? "running" : "lost (no exit recorded; killed by a reboot or crash)";
};

const tailText = (text: string, max: number) => (text.length > max ? `…${text.slice(-max)}` : text);

const withTempIndex = <T>(wt: string, h: string, fn: (env: Record<string, string | undefined>) => T): T | undefined => {
	const idx = (git(wt, ["rev-parse", "--path-format=absolute", "--git-path", "index"]).stdout || "").trim();
	const tmpIndex = join(h, `.salvage-index.${process.pid}`);
	try {
		rmSync(tmpIndex, { force: true });
		if (idx && existsSync(idx)) copyFileSync(idx, tmpIndex);
	} catch {}
	const env = { ...process.env, GIT_INDEX_FILE: tmpIndex };
	try {
		return git(wt, ["add", "-A"], env).status === 0 ? fn(env) : undefined;
	} finally {
		try { rmSync(tmpIndex, { force: true }); } catch {}
	}
};

const salvageWorktree = (h: string, st: JobStatus) => {
	if (!st.worktree || !existsSync(st.worktree) || !["timeout", "lost", "failed", "killed", "done"].includes(st.state)) return undefined;
	const wt = st.worktree;
	if (git(wt, ["rev-parse", "--git-dir"]).status !== 0 || !(git(wt, ["status", "--porcelain"]).stdout || "").trim()) return undefined;
	return withTempIndex(wt, h, env => {
		const head = (git(wt, ["rev-parse", "HEAD"]).stdout || "").trim();
		const treeRes = git(wt, ["write-tree"], env);
		if (treeRes.status !== 0) return undefined;
		const tree = (treeRes.stdout || "").trim();
		const base = head || "HEAD";
		const stat = (git(wt, ["diff", "--cached", "--shortstat", base], env).stdout || "").trim();
		const files = (git(wt, ["diff", "--cached", "--name-only", base], env).stdout || "").split("\n").map(x => x.trim()).filter(Boolean).sort();
		const patchPath = join(h, "salvage.patch");
		writeAtomic(patchPath, git(wt, ["diff", "--cached", "--binary", base], env).stdout || "");
		let ref = "";
		if (head && tree) {
			const c = git(wt, ["-c", "user.name=omp-bot-helper", "-c", "user.email=omp-bot-helper@localhost", "commit-tree", tree, "-p", head, "-m", `salvage ${st.name} (${st.state})`]);
			if (c.status === 0) {
				ref = `refs/salvage/${st.name}`;
				git(wt, ["update-ref", ref, (c.stdout || "").trim()]);
			}
		}
		return { salvage_ref: ref, salvage_patch: patchPath, salvage_stat: stat, salvage_files: files };
	});
};

const worktreeDiffLines = (wt: string, base: string, h: string) => {
	if (!wt || !base || !existsSync(wt) || git(wt, ["rev-parse", "--git-dir"]).status !== 0) return { lines: 0, files: [] as string[], stat: "" };
	return withTempIndex(wt, h, env => {
		let lines = 0;
		for (const line of (git(wt, ["diff", "--cached", "--numstat", base], env).stdout || "").split("\n")) {
			const p = line.split("\t");
			if (p.length >= 2) lines += (Number(p[0]) || 0) + (Number(p[1]) || 0);
		}
		const files = (git(wt, ["diff", "--cached", "--name-only", base], env).stdout || "").split("\n").map(x => x.trim()).filter(Boolean).sort();
		const stat = (git(wt, ["diff", "--cached", "--shortstat", base], env).stdout || "").trim();
		return { lines, files, stat };
	}) || { lines: 0, files: [] as string[], stat: "" };
};

const writeReceipt = (
	h: string,
	st: JobStatus,
	checkInfo?: CheckReceipt,
	extraReasons?: string[],
	extraFields?: Partial<WorkerReceipt>,
): WorkerReceipt => {
	const receiptPath = join(h, "receipt.json");
	const job = readJson<JobSpec>(join(h, "job.json"));
	const salvage = salvageWorktree(h, st);
	const baseSha = st.base_sha || job?.base_sha || "";
	let headSha = "";
	let dirty = false;
	let touched: string[] = [];
	let diffStat = "";
	const gitDir = st.worktree && existsSync(st.worktree) ? st.worktree : st.cwd && existsSync(st.cwd) ? st.cwd : "";
	if (gitDir && git(gitDir, ["rev-parse", "--git-dir"]).status === 0) {
		const hr = git(gitDir, ["rev-parse", "HEAD"]);
		if (hr.status === 0) headSha = (hr.stdout || "").trim();
		const sr = git(gitDir, ["status", "--porcelain"]);
		const dirtyFiles: string[] = [];
		if (sr.status === 0) {
			for (const line of (sr.stdout || "").split("\n")) {
				if (!line.trim()) continue;
				dirty = true;
				const file = line.slice(3).trim();
				if (file) dirtyFiles.push(file);
			}
		}
		const files = new Set<string>(dirtyFiles);
		if (baseSha) {
			const dr = git(gitDir, ["diff", "--name-only", baseSha]);
			if (dr.status === 0) {
				for (const line of (dr.stdout || "").split("\n")) {
					if (line.trim()) files.add(line.trim());
				}
			}
			const statRes = git(gitDir, ["diff", "--shortstat", baseSha]);
			if (statRes.status === 0) diffStat = (statRes.stdout || "").trim();
		}
		touched = Array.from(files).sort().slice(0, 100);
	}
	const blockReasons: string[] = [];
	if (st.state !== "done") blockReasons.push(`state=${st.state}`);
	if (String(st.rc) !== "0") blockReasons.push(`rc=${st.rc}`);
	if (dirty) blockReasons.push("dirty");
	const isRepoJob = Boolean(st.worktree || st.repo || job?.worktree || job?.repo || (baseSha && gitDir));
	if (isRepoJob) {
		if (!baseSha || !headSha) {
			if (!blockReasons.includes("missing_git_refs")) blockReasons.push("missing_git_refs");
		} else if (headSha === baseSha) {
			if (!blockReasons.includes("head==base")) blockReasons.push("head==base");
		}
	}
	if (extraReasons?.length) for (const r of extraReasons) if (r && !blockReasons.includes(r)) blockReasons.push(r);
	const hasValidScore = typeof extraFields?.score === "number" && Number.isFinite(extraFields.score);
	if (job?.score_cmd && !hasValidScore && !blockReasons.includes("score_invalid")) blockReasons.push("score_invalid");
	const cleanCommit = isRepoJob && st.state === "done" && !dirty && Boolean(baseSha && headSha && headSha !== baseSha);
	const receipt: WorkerReceipt = {
		name: st.name,
		...(st.swarm ? { swarm: st.swarm } : {}),
		run_id: st.run_id,
		state: st.state,
		rc: st.rc,
		started_at: st.started_at,
		finished_at: st.finished_at,
		cwd: st.cwd,
		...(st.repo ? { repo: st.repo } : {}),
		...(st.worktree ? { worktree: st.worktree } : {}),
		...(baseSha ? { base_sha: baseSha } : {}),
		...(headSha ? { head_sha: headSha } : {}),
		...(gitDir ? { dirty } : {}),
		promotable: isRepoJob ? blockReasons.length === 0 && cleanCommit : blockReasons.length === 0,
		commit: cleanCommit,
		block_reasons: blockReasons,
		...(touched.length ? { touched } : {}),
		...(diffStat ? { diff_stat: diffStat } : {}),
		...(checkInfo ? { check: checkInfo } : {}),
		...(job?.score_cmd ? { score: hasValidScore ? (extraFields!.score as number) : null, score_dir: (extraFields?.score_dir as "min" | "max" | undefined) || job.score_dir || "min", score_cmd: job.score_cmd } : {}),
		...(salvage?.salvage_ref ? { salvage_ref: salvage.salvage_ref } : {}),
		...(salvage ? { salvage_patch: salvage.salvage_patch, salvage_stat: salvage.salvage_stat, salvage_files: salvage.salvage_files } : {}),
		...extraFields,
		usage: st.usage || emptyUsage(),
		out: join(h, "out"),
		...(st.summary ? { summary: st.summary } : {}),
	};
	writeAtomic(receiptPath, `${JSON.stringify(receipt, null, 2)}\n`);
	if (st.receipt !== receiptPath) writeStatus(h, { ...st, receipt: receiptPath });
	return receipt;
};

const emitSwarmWake = (swarm: string, botDir = dir) => {
	const homeDir = join(botDir, "helper-jobs");
	const swarms = join(botDir, "swarms");
	const members: { name: string; h: string; st: JobStatus }[] = [];
	for (const n of jobsIn(botDir)) {
		const h = join(homeDir, n);
		const st = readStatus(h);
		if (st?.swarm === swarm) members.push({ name: n, h, st });
	}
	if (!members.length) return;
	const expected = Math.max(0, ...members.map(m => m.st.swarm_size || 0));
	if (expected > 0 && members.length < expected) return;
	for (const m of members) {
		if (!isTerminal(m.st.state)) return;
	}
	mkdirSync(swarms, { recursive: true });
	const wokenPath = join(swarms, `${swarm}.woken`);
	try {
		writeFileSync(wokenPath, `${new Date().toISOString()}\n`, { flag: "wx" });
	} catch (err) {
		if ((err as NodeJS.ErrnoException)?.code === "EEXIST") return;
		throw err;
	}
	let totalCost = 0;
	let totalTokens = 0;
	const counts: Record<string, number> = {};
	const workers: Record<string, unknown>[] = [];
	const lines: string[] = [];
	for (const m of members) {
		const r = readJson<WorkerReceipt>(join(m.h, "receipt.json")) || writeReceipt(m.h, m.st);
		const reasons = r.promotable === true ? [] : r.block_reasons?.length ? r.block_reasons : ["unverified"];
		counts[r.state] = (counts[r.state] || 0) + 1;
		totalCost = Number((totalCost + (r.usage?.cost_usd || 0)).toFixed(9));
		totalTokens += r.usage?.total_tokens || 0;
		const sha = r.base_sha && r.head_sha ? `${r.base_sha.slice(0, 7)}..${r.head_sha.slice(0, 7)}` : "";
		const files = r.touched?.length ? `${r.touched.length}f` : "0f";
		const checkTag = r.check ? ` check=${r.check.exit_code}` : "";
		const costTag = `${formatCost(r.usage?.cost_usd || 0)} (${r.usage?.total_tokens || 0}tok)`;
		const blockedTag = reasons.length ? ` BLOCKED (${reasons.join(", ")})` : "";
		lines.push(`- ${r.name}: ${r.state}${blockedTag}${checkTag} | ${costTag}${sha ? ` | ${sha} ${files}` : ""}${r.dirty ? " dirty" : ""} | ${join(m.h, "receipt.json")}`);
		workers.push({
			name: r.name,
			state: r.state,
			rc: r.rc,
			promotable: reasons.length === 0,
			block_reasons: reasons,
			base_sha: r.base_sha || "",
			head_sha: r.head_sha || "",
			dirty: Boolean(r.dirty),
			touched: r.touched || [],
			usage: r.usage,
			receipt: join(m.h, "receipt.json"),
			worktree: r.worktree || "",
		});
	}
	const rollupPath = join(swarms, `${swarm}.json`);
	writeAtomic(
		rollupPath,
		`${JSON.stringify(
			{
				swarm,
				finished_at: new Date().toISOString(),
				count: members.length,
				counts,
				total_tokens: totalTokens,
				total_cost_usd: totalCost,
				workers,
			},
			null,
			2,
		)}\n`,
	);
	const summaryCounts = Object.entries(counts)
		.map(([k, v]) => `${k}=${v}`)
		.join(" ");
	const body = [
		`Swarm ${swarm} finished (${members.length} workers: ${summaryCounts}; ${formatCost(totalCost)}, ${totalTokens} tok).`,
		`Rollup: ${rollupPath}`,
		"",
		...lines,
	].join("\n");
	note(botDir, body, 1, true);
};

function report(h: string) {
	const n = h.slice(home.length + 1);
	const st = readStatus(h);
	const receipt = st ? readJson<WorkerReceipt>(join(h, "receipt.json")) || writeReceipt(h, st) : undefined;
	if (st?.swarm) {
		emitSwarmWake(st.swarm);
		return;
	}
	const out = read(join(h, "out"));
	const log = read(join(h, "log"));
	const err = read(join(h, "err"));
	const fallback = [log ? tailText(log, 4000) : "", err ? tailText(err, 1500) : ""].filter(Boolean).join("\n--- stderr ---\n");
	const tail = out ? tailText(out, 6000) : fallback || "(no output)";
	const meta: string[] = [];
	if (st?.worktree) meta.push(`Worktree: ${st.worktree}`);
	if (receipt) {
		meta.push(`Receipt: ${join(h, "receipt.json")}`);
		const reasons = receipt.promotable === true ? [] : receipt.block_reasons?.length ? receipt.block_reasons : ["unverified"];
		if (reasons.length) meta.push(`BLOCKED (${reasons.join(", ")})`);
		const u = receipt.usage;
		meta.push(`Usage: ${formatCost(u.cost_usd)} (${u.total_tokens} tok, ${u.turns} turns${u.models.length ? `, ${u.models.join(",")}` : ""})`);
		if (receipt.base_sha && receipt.head_sha) {
			meta.push(`Git: ${receipt.base_sha.slice(0, 7)}..${receipt.head_sha.slice(0, 7)}${receipt.touched?.length ? ` (${receipt.touched.length} files)` : ""}${receipt.dirty ? " [dirty]" : ""}`);
		}
	}
	if (st?.summary) meta.push(`Summary: ${st.summary}`);
	const header = `Helper ${n} ${stateLabel(h)}. Task: ${read(join(h, "task")).slice(0, 300)}`;
	const body = meta.length ? `${header}\n${meta.join("\n")}\n\n${tail}\n\nFull output: ${join(h, "out")}` : `${header}\n\n${tail}\n\nFull output: ${join(h, "out")}`;
	note(dir, body, 1, true);
}

const cleaned = (h: string, st: JobStatus) => {
	if (st.worktree) writeStatus(h, { ...st, worktree: "" });
	const rp = join(h, "receipt.json");
	const pr = readJson<WorkerReceipt>(rp);
	if (pr) writeAtomic(rp, `${JSON.stringify({ ...pr, worktree: "", worktree_cleaned: true }, null, 2)}\n`);
};

const killed = (h: string, st: JobStatus) => {
	if (isTerminal(st.state)) return false;
	writeStatus(h, {
		...st,
		state: "killed",
		child_pid: "",
		finished_at: new Date().toISOString(),
		rc: "killed",
	});
	writeFileSync(join(h, "rc"), "killed");
	report(h);
	return true;
};

const parseScoreOutput = (text: string): number | null => {
	const explicit = [...text.matchAll(/(?:^|[^A-Za-z0-9_])score\s*=\s*([^\s,;]+)/gi)];
	if (explicit.length > 0) {
		const raw = explicit[explicit.length - 1][1].replace(/[)\]}]+$/g, "");
		if (!/^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$/.test(raw)) return null;
		const n = Number(raw);
		return Number.isFinite(n) ? n : null;
	}
	const bare = [...text.matchAll(/(?<![A-Za-z0-9_.])[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?(?![A-Za-z0-9_]|\.\d)/g)];
	if (bare.length === 0) return null;
	const n = Number(bare[bare.length - 1][0]);
	return Number.isFinite(n) ? n : null;
};

const parseIntClamped = (raw: string, flag: string, min: number, max: number) => {
	if (!/^-?\d+$/.test(raw.trim())) fail(`${flag} requires an integer (got "${raw}")`);
	const n = Number.parseInt(raw.trim(), 10);
	return Math.max(min, Math.min(max, n));
};

const git = (repo: string, args: string[], env?: Record<string, string | undefined>) =>
	spawnSync("git", ["-C", repo, ...args], { encoding: "utf8", ...(env ? { env } : {}) });

const removeWorktreePath = (wtPath: string, repos: string[]) => {
	const seen = new Set<string>();
	for (const r of repos) {
		if (!r || seen.has(r) || !existsSync(r)) continue;
		seen.add(r);
		git(r, ["worktree", "remove", "--force", "--", wtPath]);
		git(r, ["worktree", "prune"]);
	}
	if (pathExists(wtPath)) rmSync(wtPath, { recursive: true, force: true });
	for (const r of seen) git(r, ["worktree", "prune"]);
};

const childCleanEnv = (): Record<string, string | undefined> => {
	const env: Record<string, string | undefined> = { ...process.env };
	delete env.OMP_BOT_NAME;
	delete env.OMP_BOT_MEMORY;
	delete env.OPTCHAT_DIR;
	delete env.OPTCHAT_BOT;
	delete env.OPTCHAT_BOTS;
	const boardSock = `/run/user/${process.getuid?.() ?? 0}/omp-board/board.sock`;
	if (!(env.OMP_BOARD_SOCK || "").trim() && existsSync(boardSock)) env.OMP_BOARD_SOCK = boardSock;
	return env;
};

const pidAlive = (pid: number) => {
	if (!Number.isInteger(pid) || pid <= 0) return false;
	try {
		process.kill(pid, 0);
	} catch (err) {
		if ((err as NodeJS.ErrnoException)?.code === "ESRCH") return false;
	}
	const stat = read(`/proc/${pid}/stat`);
	if (!stat) return false;
	const idx = stat.lastIndexOf(")");
	const state = idx >= 0 ? (stat.slice(idx + 2).split(" ")[0] ?? "") : "";
	return state !== "Z" && state !== "X";
};

const procDescendants = (rootPid: number) => {
	const children = new Map<number, number[]>();
	const states = new Map<number, string>();
	let entries: string[] = [];
	try {
		entries = readdirSync("/proc");
	} catch {
		return [] as number[];
	}
	for (const e of entries) {
		if (!/^\d+$/.test(e)) continue;
		const pid = Number(e);
		const raw = read(`/proc/${e}/stat`);
		if (!raw) continue;
		const idx = raw.lastIndexOf(")");
		if (idx < 0) continue;
		const parts = raw.slice(idx + 2).split(" ");
		const state = parts[0] ?? "";
		const ppid = Number(parts[1]);
		states.set(pid, state);
		const list = children.get(ppid);
		if (list) list.push(pid);
		else children.set(ppid, [pid]);
	}
	const out: number[] = [];
	const seen = new Set<number>();
	const stack = [...(children.get(rootPid) || [])];
	while (stack.length) {
		const pid = stack.pop() as number;
		if (seen.has(pid)) continue;
		seen.add(pid);
		if (states.get(pid) !== "Z" && states.get(pid) !== "X") out.push(pid);
		for (const child of children.get(pid) || []) stack.push(child);
	}
	return out;
};

const killPids = async (pids: number[]) => {
	const uniq = [...new Set(pids.filter(p => Number.isInteger(p) && p > 0))];
	if (!uniq.length) return;
	for (const pid of uniq) {
		killGroupSafe(pid, "SIGTERM");
		killSafe(pid, "SIGTERM");
	}
	const termUntil = Date.now() + 2000;
	while (Date.now() < termUntil && uniq.some(pidAlive)) await sleep(50);
	for (const pid of uniq) {
		if (!pidAlive(pid)) continue;
		killGroupSafe(pid, "SIGKILL");
		killSafe(pid, "SIGKILL");
	}
	const killUntil = Date.now() + 500;
	while (Date.now() < killUntil && uniq.some(pidAlive)) await sleep(25);
};

const reapChildren = (botDir: string, parentRunId: string) => {
	if (!parentRunId) return;
	const hd = join(botDir, "helper-jobs");
	for (const n of jobsIn(botDir)) {
		const h = join(hd, n);
		const st = readStatus(h);
		if (!st || st.parent_run_id !== parentRunId || (st.depth ?? 0) !== 2 || isTerminal(st.state)) continue;
		const wp = live(h);
		const pids = [...new Set([wp, liveChild(h), ...(wp > 0 ? procDescendants(wp) : [])].filter(p => p > 0))];
		for (const pid of pids) { killGroupSafe(pid, "SIGKILL"); killSafe(pid, "SIGKILL"); }
		killed(h, st);
	}
	writeSwarmStatus(botDir);
};

const notifyBroken = (botDir: string, h: string, name: string, reason: string) => {
	const marker = join(h, "notified");
	try {
		writeFileSync(marker, `${new Date().toISOString()}\n`, { flag: "wx" });
	} catch (err) {
		if ((err as NodeJS.ErrnoException)?.code === "EEXIST") return;
		throw err;
	}
	const receiptPath = join(h, "receipt.json");
	try {
		note(botDir, `broken\njob: ${name}\nreason: ${reason}\nreceipt: ${receiptPath}`, 1, true);
	} catch (err) {
		try { rmSync(marker, { force: true }); } catch {}
		throw err;
	}
};

const markReaped = (
	botDir: string,
	h: string,
	name: string,
	st: JobStatus,
	state: JobState,
	rc: string,
	reason: string,
) => {
	const finished = new Date().toISOString();
	const next: JobStatus = {
		...st,
		state,
		rc,
		finished_at: finished,
		child_pid: "",
		pid: "",
	};
	writeStatus(h, next);
	writeFileSync(join(h, "rc"), rc);
	const extra = `watchdog_reaped:${reason}`;
	writeReceipt(h, next, undefined, [extra]);
	reapChildren(botDir, next.run_id);
	if (next.swarm) emitSwarmWake(next.swarm, botDir);
	else notifyBroken(botDir, h, name, reason);
	writeSwarmStatus(botDir);
	return {
		bot: botDir.slice(join(STATE, "bots").length + 1),
		job: name,
		reason,
		state,
		rc,
		receipt: join(h, "receipt.json"),
	};
};

const boardCall = async (payload: Record<string, unknown>): Promise<Record<string, unknown>> => {
	let token = (process.env.OMP_BOARD_TOKEN || "").trim();
	if (!token) {
		const tokenFile = (process.env.OMP_BOARD_TOKEN_FILE || "").trim() || join((process.env.XDG_CONFIG_HOME || "").trim() || join(homedir(), ".config"), "omp-board", "token");
		try {
			token = readFileSync(tokenFile, "utf8").trim();
		} catch {
			token = "";
		}
	}
	if (!token) throw new Error("board: no token; set OMP_BOARD_TOKEN");
	const sockPath = (process.env.OMP_BOARD_SOCK || "").trim();
	const tcpSpec = (process.env.OMP_BOARD_TCP || "").trim();
	let connectOpts: { path: string } | { host: string; port: number };
	if (sockPath) connectOpts = { path: sockPath };
	else if (tcpSpec) {
		const at = tcpSpec.lastIndexOf(":");
		const host = tcpSpec.startsWith("[") ? tcpSpec.slice(1, tcpSpec.indexOf("]")) : tcpSpec.slice(0, at);
		const port = Number(tcpSpec.slice(at + 1));
		connectOpts = { host, port };
	} else {
		const runtime = (process.env.XDG_RUNTIME_DIR || "").trim() || join(homedir(), ".cache");
		connectOpts = { path: join(runtime, "omp-board", "board.sock") };
	}
	const body = JSON.stringify({ v: 1, token, ...payload }) + "\n";
	return await new Promise<Record<string, unknown>>((resolveCall, rejectCall) => {
		const sock = createConnection(connectOpts);
		let buf = "";
		let settled = false;
		const finish = (fn: () => void) => {
			if (settled) return;
			settled = true;
			clearTimeout(timer);
			try {
				sock.destroy();
			} catch {}
			fn();
		};
		const timer = setTimeout(() => finish(() => rejectCall(new Error("board: timed out"))), 30000);
		sock.unref();
		sock.setEncoding("utf8");
		sock.on("connect", () => sock.write(body));
		sock.on("data", (chunk: string) => {
			buf += chunk;
			const nl = buf.indexOf("\n");
			if (nl < 0) return;
			finish(() => {
				try {
					resolveCall(JSON.parse(buf.slice(0, nl)) as Record<string, unknown>);
				} catch (err) {
					rejectCall(err instanceof Error ? err : new Error(String(err)));
				}
			});
		});
		sock.on("error", err => finish(() => rejectCall(err)));
		sock.on("close", () => finish(() => rejectCall(new Error("board: connection closed"))));
	});
};

const boardErr = (answer: Record<string, unknown>) => `${String(answer.error || "refused")}${answer.detail ? `: ${String(answer.detail)}` : ""}`;

const makeUlid = () => {
	const alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
	let ts = Date.now();
	let out = "";
	for (let i = 0; i < 10; i++) {
		out = alphabet[ts & 31] + out;
		ts = Math.floor(ts / 32);
	}
	const bytes = randomBytes(16);
	for (let i = 0; i < 16; i++) out += alphabet[bytes[i] & 31];
	return out;
};

const topicAllowedForDomain = (domain: "personal" | "work", topic: string): boolean => {
	const matches = (prefixes: string[]) => prefixes.some(p => topic === p || topic.startsWith(`${p}/`));
	if (domain === "personal") return !matches(["bot/CU-Bot", "bot/CU-Worker", "cu"]);
	return !matches(["dispatch", "bot/Robert", "bot/Lloyd"]);
};

const DEEPSEEK_SWARM_PRIMARY = "vercel-ai-gateway/deepseek/deepseek-v4.1-flash-1214@parasail";
const DEEPSEEK_SWARM_PRIMARY_BASE = "vercel-ai-gateway/deepseek/deepseek-v4.1-flash-1214";
const DEEPSEEK_SWARM_BACKUP = "stencil/deepseek/deepseek-v4.1-flash";
const DEEPSEEK_SWARM_GW_FALLBACKS = [
	"vercel-ai-gateway/deepseek/deepseek-v4.1-flash@fireworks",
	"vercel-ai-gateway/deepseek/deepseek-v4.1-flash@baseten",
];

const isWorkDomain = (botName: string, domain = ""): boolean => {
	return domain.trim().toLowerCase() === "work" || ["cu-bot", "cu-worker"].includes(botName.trim().toLowerCase());
};

const isStencilModel = (model: string): boolean => {
	return model.trim().toLowerCase().startsWith("stencil/");
};

const deepSeekFallbackChain = (botName: string, domain = ""): string[] => {
	return isWorkDomain(botName, domain)
		? [...DEEPSEEK_SWARM_GW_FALLBACKS]
		: [DEEPSEEK_SWARM_BACKUP, ...DEEPSEEK_SWARM_GW_FALLBACKS];
};

const readConfigDisabledProviders = (configPath: string): string[] => {
	const raw = read(configPath);
	if (!raw) return [];
	try {
		const parsed = JSON.parse(raw) as { disabledProviders?: unknown };
		if (Array.isArray(parsed?.disabledProviders)) return parsed.disabledProviders.map(String);
	} catch {}
	const m = /"disabledProviders"\s*:\s*\[([^\]]*)\]/.exec(raw);
	if (!m) return [];
	return Array.from(m[1].matchAll(/"([^"]+)"/g), x => x[1]);
};

const helperOmpConfig = (botName: string, domain: string, readOnly: boolean): Record<string, unknown> => {
	const work = isWorkDomain(botName, domain);
	const chain = deepSeekFallbackChain(botName, domain);
	const fallbackChains: Record<string, string[]> = {
		[DEEPSEEK_SWARM_PRIMARY]: chain,
		[DEEPSEEK_SWARM_PRIMARY_BASE]: chain,
	};
	const configPaths = [join(homedir(), ".omp", "agent", "config.yml")];
	const extraCfg = (process.env.OMP_BOT_HELPER_CONFIG || "").trim();
	if (extraCfg && existsSync(extraCfg)) configPaths.push(extraCfg);
	if (work) {
		for (const configPath of configPaths) {
			const raw = read(configPath);
			const fm = /"fallbackChains"\s*:\s*(\{[\s\S]*?\})\s*(?:,|\})/.exec(raw);
			if (!fm) continue;
			try {
				const existing = JSON.parse(fm[1]) as Record<string, unknown>;
				for (const [k, v] of Object.entries(existing)) {
					if (Array.isArray(v) && v.some(x => typeof x === "string" && isStencilModel(x))) {
						fallbackChains[k] = v.filter((x): x is string => typeof x === "string" && !isStencilModel(x));
					}
				}
			} catch {}
		}
	}
	const cfg: Record<string, unknown> = {
		advisor: { enabled: false },
		retry: {
			modelFallback: true,
			fallbackOn: "any",
			rateLimitWalksChain: true,
			fallbackChains,
		},
	};
	if (work) {
		const disabled = new Set<string>();
		for (const configPath of configPaths) {
			for (const p of readConfigDisabledProviders(configPath)) disabled.add(p);
		}
		disabled.add("stencil");
		cfg.disabledProviders = Array.from(disabled);
	}
	if (readOnly) {
		cfg.tools = { xdev: false };
		cfg.mcp = { enableProjectConfig: false };
		cfg.grep = { enabled: true };
		cfg.glob = { enabled: true };
		cfg.find = { enabled: "on" };
	}
	return cfg;
};

if (cmd === "start") {
	const rawDepth = (process.env.OMP_HELPER_DEPTH || "0").trim();
	const parentDepth = /^\d+$/.test(rawDepth) ? Number.parseInt(rawDepth, 10) : 0;
	if (parentDepth >= 2) fail("max helper recursion depth 2 reached");
	const parentRunId = (process.env.OMP_HELPER_PARENT_RUN_ID || "").trim();
	const rawParentDeadline = (process.env.OMP_HELPER_PARENT_DEADLINE_MS || "").trim();
	const parentDeadlineMs = /^\d+$/.test(rawParentDeadline) ? Number.parseInt(rawParentDeadline, 10) : 0;
	const jobDepth = parentDepth + 1;
	let name = "";
	let cwdArg = "";
	let worktreeRepo = "";
	let worktreeRef = "";
	let swarm = "";
	let swarmSize = 0;
	let domainFlag = "";
	let force = false;
	let readOnly = false;
	let checkCmd = "";
	let checkRoundsExplicit: number | undefined;
	let checkTimeout = 300;
	let maxTime = 3600;
	let stallTimeout = 600;
	let timeoutClass = "";
	let timeoutExplicit: number | undefined;
	let gateUsed = false;
	let noWorktree = false;
	let maxDiffLines = 0;
	let spinLimit = defaultSpinLimit;
	let resumeFrom = "";
	let scoreCmd = "";
	let scoreDir: "min" | "max" = "min";
	let scoreDirExplicit = false;
	let workstream = "";
	let doing = "";
	const taskWords: string[] = [];
	let endOfFlags = false;

	const valueFlags = new Set([
		"--cwd",
		"--worktree",
		"--ref",
		"--swarm",
		"--swarm-size",
		"--domain",
		"--check",
		"--check-rounds",
		"--check-timeout",
		"--gate",
		"--gate-rounds",
		"--max-diff-lines",
		"--spin-limit",
		"--resume-from",
		"--score-cmd",
		"--score-dir",
		"--max-time",
		"--stall-timeout",
		"--class",
		"--timeout",
		"--workstream",
	]);
	const boolFlags = new Set(["--force", "--read-only", "--no-worktree"]);

	for (let i = 0; i < cmdArgs.length; i++) {
		const a = cmdArgs[i];
		if (!endOfFlags && a === "--") {
			endOfFlags = true;
			continue;
		}
		if (!endOfFlags) {
			const eq = a.indexOf("=");
			const flag = eq > 0 ? a.slice(0, eq) : a;
			if (boolFlags.has(a)) {
				if (a === "--force") force = true;
				else if (a === "--read-only") readOnly = true;
				else if (a === "--no-worktree") noWorktree = true;
				continue;
			}
			if (valueFlags.has(flag)) {
				let val = "";
				if (eq > 0) val = a.slice(eq + 1);
				else {
					if (i + 1 >= cmdArgs.length) fail(`${flag} requires a value`);
					val = cmdArgs[++i];
				}
				if (flag === "--cwd") cwdArg = val;
				else if (flag === "--workstream") {
					const parts = val.split("|").map(part => part.trim());
					if (parts.length > 2 || !parts[0] || val.includes("\n")) fail('--workstream needs "NAME" or "NAME | what it is doing" on one line');
					workstream = parts[0];
					doing = parts[1] ? stepText(parts[1]) : "";
				}
				else if (flag === "--worktree") worktreeRepo = val;
				else if (flag === "--ref") worktreeRef = val;
				else if (flag === "--swarm") {
					if (!/^[A-Za-z0-9._-]+$/.test(val) || val.startsWith(".")) fail(`bad swarm id "${val}"`);
					swarm = val;
				} else if (flag === "--swarm-size") swarmSize = parseIntClamped(val, "--swarm-size", 1, 1000);
				else if (flag === "--domain") domainFlag = val;
				else if (flag === "--check") checkCmd = val;
				else if (flag === "--check-rounds") checkRoundsExplicit = parseIntClamped(val, "--check-rounds", 0, 5);
				else if (flag === "--gate") {
					checkCmd = val;
					gateUsed = true;
				} else if (flag === "--gate-rounds") checkRoundsExplicit = parseIntClamped(val, "--gate-rounds", 0, 5);
				else if (flag === "--max-diff-lines") maxDiffLines = parseIntClamped(val, "--max-diff-lines", 1, 10000000);
				else if (flag === "--spin-limit") spinLimit = parseIntClamped(val, "--spin-limit", 0, 1000);
				else if (flag === "--resume-from") resumeFrom = val;
				else if (flag === "--score-cmd") scoreCmd = val;
				else if (flag === "--score-dir") {
					if (val !== "min" && val !== "max") fail(`--score-dir must be min or max (got "${val}")`);
					scoreDir = val;
					scoreDirExplicit = true;
				}
				else if (flag === "--check-timeout") checkTimeout = parseIntClamped(val, "--check-timeout", 10, 3600);
				else if (flag === "--max-time") maxTime = parseIntClamped(val, "--max-time", 30, 28800);
				else if (flag === "--stall-timeout") stallTimeout = parseIntClamped(val, "--stall-timeout", 0, 28800);
				else if (flag === "--class") {
					if (val !== "mechanical" && val !== "deep") fail(`--class must be mechanical or deep (got "${val}")`);
					timeoutClass = val;
				} else if (flag === "--timeout") {
					if (!/^\d+$/.test(val.trim()) || Number(val) <= 0) fail(`--timeout requires a positive integer (got "${val}")`);
					timeoutExplicit = parseIntClamped(val, "--timeout", 1, 28800);
				}
				continue;
			}
			if (a.startsWith("-") && a !== "-") fail(`unknown option "${a}"`);
		}
		if (!name) {
			name = a;
		} else {
			taskWords.push(a);
		}
	}

	if (!name) fail(usage);
	const jobDomain = (domainFlag || process.env.OMP_BOT_HELPER_DOMAIN || "").trim().toLowerCase();
	if (jobDomain && jobDomain !== "personal" && jobDomain !== "work") fail("--domain must be personal or work");
	const requestedModel = (process.env.OMP_BOT_HELPER_MODEL || "").trim();
	if (isWorkDomain(bot, jobDomain) && isStencilModel(requestedModel)) fail(`domain work / CU-Bot may not use stencil model "${requestedModel}"`);
	if (timeoutExplicit !== undefined) maxTime = timeoutExplicit;
	else if (timeoutClass === "mechanical") maxTime = 300;
	else if (timeoutClass === "deep") maxTime = 1500;
	if (noWorktree && worktreeRepo) fail("--no-worktree cannot be combined with --worktree");
	if (resumeFrom && !worktreeRepo) fail("--resume-from requires --worktree");
	if (parentDepth === 1) {
		if (worktreeRepo) fail("nested worktrees are not allowed at depth 2");
		readOnly = true;
		maxTime = Math.min(maxTime, 300);
		if (parentDeadlineMs > 0) maxTime = Math.min(maxTime, Math.max(1, Math.floor((parentDeadlineMs - Date.now()) / 1000) - 30));
		if (parentRunId) {
			const active = jobs().filter(n => {
				const jh = join(home, n);
				const st = readStatus(jh);
				return Boolean(st && st.parent_run_id === parentRunId && !isTerminal(st.state) && (live(jh) > 0 || liveChild(jh) > 0));
			});
			if (active.length >= 4) fail("max 4 active children per parent_run_id reached");
		}
	}
	const h = at(name);
	if (live(h) || liveChild(h)) fail(`${name} is already active or locked; refusing to start a duplicate`);
	mkdirSync(home, { recursive: true });
	const lockPath = join(home, `.${name}.lock`);
	if (!acquireLock(lockPath)) fail(`${name} is already active or locked; refusing to start a duplicate`);
	let lockHandedOff = false;
	process.on("exit", () => {
		if (!lockHandedOff) releaseLock(lockPath);
	});
	if (cwdArg && worktreeRepo) fail("--cwd and --worktree are mutually exclusive");
	if (worktreeRef && !worktreeRepo) fail("--ref requires --worktree");
	if (swarmSize > 0 && !swarm) fail("--swarm-size requires --swarm");

	const checkRounds = checkRoundsExplicit !== undefined ? checkRoundsExplicit : gateUsed || maxDiffLines > 0 ? 1 : 2;
	if (readOnly && ((checkRoundsExplicit !== undefined && checkRoundsExplicit > 0) || checkCmd)) fail("--read-only cannot be combined with --check/--gate or --check-rounds > 0");
	if (readOnly && scoreCmd) fail("--read-only cannot be combined with --score-cmd");
	if (checkCmd && !checkCmd.trim()) fail("--check command is empty");
	if (scoreCmd && !scoreCmd.trim()) fail("--score-cmd command is empty");
	if (scoreDirExplicit && !scoreCmd) fail("--score-dir requires --score-cmd");

	let cwd = process.cwd();
	let repo = "";
	let worktree = "";
	const wtRoot = join(dir, "worktrees");

	if (cwdArg) {
		cwd = resolve(cwdArg);
		if (!existsSync(cwd) || !statSync(cwd).isDirectory()) fail(`--cwd directory does not exist: ${cwd}`);
	} else if (worktreeRepo) {
		cwd = join(wtRoot, name);
	}

	let resume: WorkerReceipt | undefined;
	if (resumeFrom) {
		const rh = at(resumeFrom);
		const rr = readJson<WorkerReceipt>(join(rh, "receipt.json"));
		if (!rr || (!rr.salvage_ref && !rr.salvage_patch)) fail(`--resume-from "${resumeFrom}" has no salvage data`);
		resume = rr;
	}
	let task = (taskWords.length ? taskWords.join(" ") : readFileSync(0, "utf8")).trim() || fail("the task is empty");
	if (workstream) task += `\n\ny0usaf sees one line about this job. Now, and each time you move to a new step, run: omp-bot-helper --bot ${bot} say ${name} "what you are doing", in at most 40 plain characters and with no code or job names, like "fixing two wrong cases" or "waiting for the build".`;
	if (resume) {
		const note = [
			`RESUME FROM ${resumeFrom} (state=${resume.state}, rc=${resume.rc})`,
			`salvage_ref: ${resume.salvage_ref || "(none)"}`,
			`diff: ${resume.salvage_stat || "(none)"}`,
			`files: ${(resume.salvage_files || []).join(", ") || "(none)"}`,
			"note: previous edits were restored into this worktree; continue and finish the task below.",
		].join("\n");
		task = `${note}\n\n${task}`;
	}

	const prev = readStatus(h);
	const defaultWt = join(wtRoot, name);
	const clearWorktrees = (paths: (string | undefined)[], repo: string) => {
		const existingPaths = [...new Set(paths.filter((p): p is string => Boolean(p) && pathExists(p)))];
		if (existingPaths.length > 0) {
			if (!force) fail(`worktree ${existingPaths[0]} already exists (pass --force or run clean ${name})`);
			for (const p of existingPaths) removeWorktreePath(p, [prev?.repo || "", repo]);
			return;
		}
		if (prev?.worktree && prev.repo && prev.repo !== repo && existsSync(prev.repo)) git(prev.repo, ["worktree", "prune"]);
	};
	if (worktreeRepo) {
		repo = resolve(worktreeRepo);
		const checkRepo = git(repo, ["rev-parse", "--git-dir"]);
		if (checkRepo.status !== 0) fail(`not a git repo: ${repo}`);
		if (!worktreeRef && !force) {
			const dirty = git(repo, ["status", "--porcelain"]);
			if (dirty.status !== 0) fail(`git status failed in ${repo}: ${(dirty.stderr || "").trim()}`);
			if ((dirty.stdout || "").trim().length > 0) fail(`repo ${repo} has uncommitted changes (pass --ref or --force)`);
		}
		git(repo, ["worktree", "prune"]);
		worktree = defaultWt;
		clearWorktrees([worktree, prev?.worktree], repo);
		mkdirSync(wtRoot, { recursive: true });
		const add = git(repo, ["worktree", "add", "--detach", "--", worktree, worktreeRef || "HEAD"]);
		if (add.status !== 0) fail(`git worktree add failed: ${(add.stderr || add.stdout || "").trim()}`);
		cwd = worktree;
		if (resume) {
			let restored = false;
			const patchPath = resume.salvage_patch || join(home, resumeFrom, "salvage.patch");
			if (patchPath && existsSync(patchPath) && readRaw(patchPath).length > 0) restored = git(worktree, ["apply", "--binary", "--whitespace=nowarn", patchPath]).status === 0;
			if (!restored && resume.salvage_ref) {
				restored = git(worktree, ["cherry-pick", "--no-commit", resume.salvage_ref]).status === 0;
				if (!restored) git(worktree, ["cherry-pick", "--abort"]);
			}
			if (!restored) fail(`--resume-from "${resumeFrom}" could not restore salvage`);
		}
	} else {
		clearWorktrees([prev?.worktree, defaultWt], "");
	}

	let baseSha = "";
	if (existsSync(cwd)) {
		const br = git(cwd, ["rev-parse", "HEAD"]);
		if (br.status === 0) baseSha = (br.stdout || "").trim();
	}
	if (swarm) rmSync(join(swarmsDir, `${swarm}.woken`), { force: true });

	const runId = randomBytes(8).toString("hex");
	mkdirSync(h, { recursive: true });
	writeAtomic(join(h, "pid"), "");
	for (const f of ["rc", "out", "err", "log"]) writeFileSync(join(h, f), "");
	rmSync(join(h, "check-last.txt"), { force: true });
	rmSync(join(h, "check.out"), { force: true });
	rmSync(join(h, "receipt.json"), { force: true });
	writeFileSync(join(h, "task"), task);
	writeFileSync(join(h, "cwd"), cwd);

	const cfg = helperOmpConfig(bot, jobDomain, readOnly);
	writeFileSync(join(h, "config.yml"), JSON.stringify(cfg));

	const jobSpec: JobSpec = {
		name,
		run_id: runId,
		task,
		cwd,
		worktree,
		repo,
		...(baseSha ? { base_sha: baseSha } : {}),
		...(swarm ? { swarm } : {}),
		...(swarmSize > 0 ? { swarm_size: swarmSize } : {}),
		read_only: readOnly,
		depth: jobDepth,
		...(parentRunId ? { parent_run_id: parentRunId } : {}),
		check: checkCmd.trim(),
		check_rounds: checkRounds,
		check_timeout: checkTimeout,
		max_time: maxTime,
		stall_timeout: stallTimeout,
		spin_limit: spinLimit,
		...(maxDiffLines > 0 ? { max_diff_lines: maxDiffLines } : {}),
		...(resumeFrom ? { resume_from: resumeFrom } : {}),
		...(scoreCmd.trim() ? { score_cmd: scoreCmd.trim(), score_dir: scoreDir } : {}),
	};
	writeAtomic(join(h, "job.json"), `${JSON.stringify(jobSpec, null, 2)}\n`);

	const initialStatus: JobStatus = {
		name,
		state: "starting",
		run_id: runId,
		started_at: new Date().toISOString(),
		finished_at: "",
		cwd,
		worktree,
		repo,
		...(baseSha ? { base_sha: baseSha } : {}),
		...(swarm ? { swarm } : {}),
		...(swarmSize > 0 ? { swarm_size: swarmSize } : {}),
		read_only: readOnly,
		depth: jobDepth,
		...(parentRunId ? { parent_run_id: parentRunId } : {}),
		check_rounds: 0,
		child_pid: "",
		rc: "",
		summary: "",
		task,
	};
	writeStatus(h, initialStatus);

	const envToPass: Record<string, string | undefined> = { ...process.env, OMP_BOT_STATE: STATE, ...(jobDomain ? { OMP_BOT_HELPER_DOMAIN: jobDomain } : {}) };
	let launchedPid = await spawnViaDaemon(daemonSockPath(), { bot, name, run_id: runId, cwd, env: envToPass });
	if (launchedPid <= 0) {
		launchedPid = spawnRunnerLocal(bot, name, runId, cwd, envToPass);
	}
	const childIdent = launchedPid > 0 ? identity(launchedPid) : "";
	writeAtomic(join(h, "pid"), childIdent);
	if (childIdent) {
		writeAtomic(lockPath, `${childIdent}\n`);
		lockHandedOff = true;
		if (workstream) appendFileSync(WORKSTREAMS, `\n${workstream} | running | ${bot}/${name} ${childIdent}${doing && ` | ${doing}`}`);
	}
	writeSwarmStatus(dir);
	console.log(`Started ${name} (pid ${launchedPid}). Its result arrives as a note to yourself; end this turn instead of waiting.`);
} else if (cmd === "_run") {
	const [name, runId] = cmdArgs;
	if (!name || !runId) process.exit(1);
	const h = at(name);
	const runLockPath = join(home, `.${name}.lock`);
	writeAtomic(runLockPath, `${identity(process.pid)}\n`);
	process.on("exit", () => releaseLock(runLockPath));
	const job = readJson<JobSpec>(join(h, "job.json"));
	const diskStatus = readStatus(h);
	if (!job || !diskStatus || job.run_id !== runId || diskStatus.run_id !== runId) process.exit(1);

	const st: JobStatus = { ...diskStatus, state: "running" };
	writeStatus(h, st);

	const saveStatus = (patch: Partial<JobStatus>) => {
		Object.assign(st, patch);
		try {
			writeStatus(h, st);
		} catch (err) {
			try {
				console.error(`omp-bot-helper: saveStatus failed: ${err instanceof Error ? err.message : String(err)}`);
			} catch {}
		}
	};

	const deadlineMs = performance.now() + job.max_time * 1000;
	const deadlineEpochMs = Date.now() + job.max_time * 1000;
	const remainingMs = () => Math.max(0, deadlineMs - performance.now());
	const gateReserveMs =
		job.check || (job.max_diff_lines || 0) > 0
			? Math.min(120000, Math.max(2000, Math.floor(job.max_time * 150)), Math.floor(job.max_time * 1000 * 0.25))
			: 0;
	const spinLimitForJob = () => (typeof job.spin_limit === "number" ? job.spin_limit : defaultSpinLimit);
	const helperModel = (process.env.OMP_BOT_HELPER_MODEL || "").trim();
	const helperDomain = (process.env.OMP_BOT_HELPER_DOMAIN || "").trim().toLowerCase();
	const replMode = process.env.OMP_HELPER_REPL_MODE !== "0" && !helperModel.startsWith("agy/") && !job.read_only;
	const jobOmpEnv = () => {
		const env = childCleanEnv();
		env.OMP_HELPER_DEPTH = String(job.depth ?? 1);
		env.OMP_HELPER_PARENT_RUN_ID = job.run_id;
		env.OMP_HELPER_PARENT_DEADLINE_MS = String(deadlineEpochMs);
		if (replMode) env.OMP_REPL_MODE_LANG = (env.OMP_REPL_MODE_LANG || "").trim() || "luin-shell";
		else delete env.OMP_REPL_MODE_LANG;
		return env;
	};

	let stopping = false;
	let activeChildPgid = 0;
	let signalEscalationTimer: ReturnType<typeof setTimeout> | null = null;
	let finalized = false;
	const totalUsage = emptyUsage();
	let lastCheckReceipt: CheckReceipt | undefined;
	const runtimeReasons: string[] = [];
	let spinReceipt: SpinInfo | undefined;
	let scoreValue: number | null = null;

	const signalChild = (pgid: number) => {
		if (pgid <= 0) return;
		killSafe(-pgid, "SIGTERM");
		signalEscalationTimer = sigkill(pgid);
	};
	const onStopSignal = () => {
		if (stopping) return;
		stopping = true;
		if (activeChildPgid > 0) signalChild(activeChildPgid);
	};
	process.on("SIGTERM", onStopSignal);
	process.on("SIGINT", onStopSignal);
	let crashing = false;
	const onFatalError = (err: unknown) => {
		if (crashing) process.exit(1);
		crashing = true;
		if (activeChildPgid > 0) killSafe(-activeChildPgid, "SIGKILL");
		activeChildPgid = 0;
		const msg = err instanceof Error ? err.message : String(err);
		try {
			console.error(`omp-bot-helper: fatal: ${msg}`);
		} catch {}
		try {
			finalize("failed", "1", { summary: `helper fatal: ${msg.slice(0, 300)}` });
		} catch {}
		process.exit(1);
	};
	process.on("uncaughtException", onFatalError);
	process.on("unhandledRejection", onFatalError);

	const finalize = (finalState: JobState, rcVal: string, extra?: Partial<JobStatus>) => {
		if (finalized) return;
		const latest = readStatus(h);
		if (!latest || latest.run_id !== runId || isTerminal(latest.state)) {
			finalized = true;
			return;
		}
		finalized = true;
		saveStatus({
			...extra,
			state: finalState,
			rc: rcVal,
			child_pid: "",
			usage: totalUsage,
			finished_at: new Date().toISOString(),
		});
		writeFileSync(join(h, "rc"), rcVal);
		if (job.score_cmd && scoreValue === null && !runtimeReasons.includes("score_invalid")) runtimeReasons.push("score_invalid");
		const extraReceipt: Partial<WorkerReceipt> = {
			...(spinReceipt ? { spin: spinReceipt } : {}),
			...(job.score_cmd ? { score: scoreValue, score_dir: job.score_dir || "min", score_cmd: job.score_cmd } : {}),
		};
		writeReceipt(h, st, lastCheckReceipt, runtimeReasons.length ? runtimeReasons : undefined, Object.keys(extraReceipt).length ? extraReceipt : undefined);
		reapChildren(dir, job.run_id);
		report(h);
		writeSwarmStatus(dir);
	};

	const runDetached = (
		bin: string,
		args: string[],
		opts: {
			cwd: string;
			env: Record<string, string | undefined>;
			timeoutMs: number;
			outPath: string;
		},
	): Promise<{ code: number; signal: string | null; timedOut: boolean; error?: string }> => {
		if (stopping) return Promise.resolve({ code: 143, signal: "SIGTERM", timedOut: false });
		return new Promise(resolveRun => {
			const outFd = openSync(opts.outPath, "w");
			let child: ChildProcess;
			try {
				child = spawn(bin, args, {
					cwd: opts.cwd,
					env: opts.env,
					detached: true,
					stdio: ["ignore", outFd, outFd],
				});
			} catch (err) {
				closeSync(outFd);
				resolveRun({ code: 127, signal: null, timedOut: false, error: String(err) });
				return;
			}
			closeSync(outFd);

			const pgid = child.pid ?? 0;
			activeChildPgid = pgid;
			if (pgid > 0) saveStatus({ child_pid: identity(pgid) });

			let timedOut = false;
			let settled = false;
			let timeoutTimer: ReturnType<typeof setTimeout> | null = null;

			const cleanup = () => {
				if (timeoutTimer) clearTimeout(timeoutTimer);
				if (signalEscalationTimer) {
					clearTimeout(signalEscalationTimer);
					signalEscalationTimer = null;
				}
				if (pgid > 0) killSafe(-pgid, "SIGKILL");
				activeChildPgid = 0;
				saveStatus({ child_pid: "" });
			};

			if (stopping) signalChild(pgid);

			const effectiveTimeout = Math.max(1, opts.timeoutMs);
			timeoutTimer = setTimeout(() => {
				timedOut = true;
				if (pgid > 0) killSafe(-pgid, "SIGKILL");
			}, effectiveTimeout);
			timeoutTimer.unref();

			child.once("error", err => {
				if (settled) return;
				settled = true;
				cleanup();
				resolveRun({ code: 127, signal: null, timedOut, error: err.message });
			});

			child.once("exit", (code, signal) => {
				if (settled) return;
				settled = true;
				cleanup();
				resolveRun({ code: code ?? (signal ? 1 : 0), signal, timedOut });
			});
		});
	};

	const buildOmpArgs = (prompt: string) => {
		const args: string[] = ["--no-session"];
		if (process.env.OMP_BOT_HELPER_MODEL) args.push("--model", process.env.OMP_BOT_HELPER_MODEL);
		if (process.env.OMP_BOT_HELPER_THINKING) args.push("--thinking", process.env.OMP_BOT_HELPER_THINKING);
		if (process.env.OMP_BOT_HELPER_CONFIG && existsSync(process.env.OMP_BOT_HELPER_CONFIG)) {
			args.push(`--config=${process.env.OMP_BOT_HELPER_CONFIG}`);
		}
		args.push(`--config=${join(h, "config.yml")}`);
		if (replMode) args.push("-e", join(ROOT, "omp", "repl-mode.ts"));
		if (job.read_only) {
			args.push("--no-extensions");
			const extDir = join(homedir(), ".omp", "agent", "ext");
			for (const extFile of ["agy.ts", "board.ts", "crest-auth.ts", "crest-reroute.ts"]) {
				const extPath = join(extDir, extFile);
				if (existsSync(extPath)) args.push("-e", extPath);
			}
			args.push("--no-skills", "--no-rules", "--no-lsp", `--tools=read,grep,glob${existsSync(join(extDir, "board.ts")) ? ",board_read" : ""}`);
		}
		args.push("--mode", "json", "-p", "--", prompt);
		return args;
	};

	const extractAssistantText = (msg: unknown): string => {
		if (!msg || typeof msg !== "object") return "";
		const m = msg as { role?: unknown; content?: unknown };
		if (m.role !== "assistant") return "";
		if (typeof m.content === "string") return m.content.trim();
		if (!Array.isArray(m.content)) return "";
		const parts: string[] = [];
		for (const b of m.content) {
			if (b && typeof b === "object" && (b as { type?: unknown }).type === "text") {
				const t = (b as { text?: unknown }).text;
				if (typeof t === "string" && t.length > 0) parts.push(t);
			}
		}
		return parts.join("\n").trim();
	};

	const runStreamingOmp = (
		bin: string,
		args: string[],
		opts: {
			cwd: string;
			env: Record<string, string | undefined>;
			timeoutMs: number;
			stallTimeoutMs: number;
			spinLimit: number;
			outPath: string;
			errPath: string;
			logPath: string;
			passHeader: string;
			append: boolean;
		},
	): Promise<{
		code: number;
		signal: NodeJS.Signals | null;
		timedOut: boolean;
		stalled: boolean;
		stallReason?: string;
		spin?: SpinInfo;
		error?: string;
	}> => {
		if (stopping) return Promise.resolve({ code: 143, signal: "SIGTERM", timedOut: false, stalled: false });
		return new Promise(resolveRun => {
			let child: ChildProcess;
			try {
				child = spawn(bin, args, {
					cwd: opts.cwd,
					env: opts.env,
					detached: true,
					stdio: ["ignore", "pipe", "pipe"],
				});
			} catch (err) {
				resolveRun({ code: 127, signal: null, timedOut: false, stalled: false, error: String(err) });
				return;
			}

			const pgid = child.pid ?? 0;
			activeChildPgid = pgid;
			if (pgid > 0) saveStatus({ child_pid: identity(pgid) });

			const MAX_LINE_BYTES = 16 * 1024 * 1024;
			const outBase = opts.append ? readRaw(opts.outPath) : "";
			if (!opts.append) writeFileSync(opts.outPath, "");
			if (!opts.append) writeFileSync(opts.errPath, "");

			let lineChunks: Buffer[] = [];
			let lineBytes = 0;
			let discardingLine = false;
			let sawJson = false;
			let passUsageTurns = 0;
			let lastEvent = "";
			let lastStatusFlush = 0;
			let latestAssistantText = "";
			let wrotePassHeader = false;
			let timedOut = false;
			let stalled = false;
			let stallReason: string | undefined;
			let spinInfo: SpinInfo | undefined;
			let lastToolKey = "", errStreak = 0, sameErrKey = "", sameErrCount = 0;
			let exited = false;
			let exitCode: number | null = null;
			let exitSignal: NodeJS.Signals | null = null;
			let settled = false;
			let timeoutTimer: ReturnType<typeof setTimeout> | null = null;
			let timeoutEscalation: ReturnType<typeof setTimeout> | null = null;
			let stallTimer: ReturnType<typeof setTimeout> | null = null;
			let stallEscalation: ReturnType<typeof setTimeout> | null = null;
			let closeGuard: ReturnType<typeof setTimeout> | null = null;

			const stamp = () => new Date().toISOString().slice(11, 19);
			const logLine = (msg: string) => {
				try {
					appendFileSync(opts.logPath, `[${stamp()}] ${msg}\n`);
				} catch {}
			};
			const noteEvent = (label: string, writeLog: boolean, forceStatus: boolean) => {
				lastEvent = label;
				if (writeLog) logLine(label);
				const now = Date.now();
				if (forceStatus || now - lastStatusFlush >= 2000) {
					lastStatusFlush = now;
					saveStatus({ last_event_at: new Date(now).toISOString(), last_event: label });
				}
			};

			const flushAssistantOut = (txt: string) => {
				if (!txt) return;
				latestAssistantText = txt;
				const prefix = opts.passHeader ? `${outBase}${opts.passHeader}` : outBase;
				writeAtomic(opts.outPath, `${prefix}${latestAssistantText}\n`);
			};

			const toolCallKey = (obj: Record<string, unknown>) => {
				const tool = String(obj.toolName || obj.tool || "?");
				const raw = obj.args ?? obj.input ?? obj.arguments ?? obj.command ?? obj.params;
				if (raw === undefined) return `${tool}:`;
				let s = "";
				if (typeof raw === "string") s = raw;
				else try { s = JSON.stringify(raw); } catch { s = String(raw); }
				return `${tool}:${s}`;
			};
			const tripSpin = (detail: string) => {
				if (spinInfo || exited || settled) return;
				spinInfo = { detail, failures: errStreak, identical: sameErrCount, last_event: lastEvent || undefined };
				logLine(`spin detected: ${detail}`);
				noteEvent(`spin detected: ${detail}`, true, true);
				if (pgid > 0) { killSafe(-pgid, "SIGTERM"); stallEscalation = sigkill(pgid); }
			};

			const handleLine = (raw: string) => {
				const line = raw.endsWith("\r") ? raw.slice(0, -1) : raw;
				if (!line) return;
				const trimmed = line.trimStart();
				if (trimmed.startsWith("{")) {
					try {
						const obj = JSON.parse(trimmed) as Record<string, unknown>;
						if (obj && typeof obj === "object" && typeof obj.type === "string") {
							sawJson = true;
							const t = obj.type;
							if (t === "session") {
								noteEvent("session started", true, true);
							} else if (t === "tool_execution_start") {
								lastToolKey = toolCallKey(obj);
								noteEvent(`tool start: ${String(obj.toolName || "?")}`, true, true);
							} else if (t === "tool_execution_end") {
								const rawArgs = obj.args ?? obj.input ?? obj.arguments ?? obj.command ?? obj.params;
								const key = rawArgs !== undefined ? toolCallKey(obj) : lastToolKey || toolCallKey(obj);
								const isErr = obj.isError === true || Boolean(obj.error);
								if (isErr) {
									errStreak += 1;
									sameErrCount = key === sameErrKey ? sameErrCount + 1 : 1;
									sameErrKey = key;
									if (opts.spinLimit > 0 && sameErrCount >= opts.spinLimit) tripSpin(`repeated_tool_error:${key.slice(0, 100)}:${sameErrCount}`);
									else if (opts.spinLimit > 0 && errStreak >= Math.max(10, opts.spinLimit + 4)) tripSpin(`tool_error_streak:${errStreak}:${key.slice(0, 100)}`);
								} else {
									errStreak = 0;
									sameErrKey = "";
									sameErrCount = 0;
								}
								noteEvent(`tool end: ${String(obj.toolName || "?")}${isErr ? " (error)" : ""}`, true, true);
							} else if (t === "message_end") {
								const m = obj.message as Record<string, unknown> | undefined;
								if (m && m.role === "assistant") {
									if (addAssistantUsage(totalUsage, m)) { passUsageTurns += 1; saveStatus({ usage: totalUsage }); }
									const txt = extractAssistantText(m);
									if (txt) flushAssistantOut(txt);
									const sr = typeof m.stopReason === "string" ? m.stopReason : "";
									const em = typeof m.errorMessage === "string" ? m.errorMessage.slice(0, 120) : "";
									noteEvent(`assistant: ${sr || "end"}${em ? ` (${em})` : ""}`, true, true);
								}
							} else if (t === "turn_end") {
								noteEvent("turn end", true, false);
							} else if (t === "agent_end") {
								const msgs = Array.isArray(obj.messages) ? obj.messages : [];
								if (passUsageTurns === 0) {
									for (const msg of msgs) if (addAssistantUsage(totalUsage, msg)) passUsageTurns += 1;
									saveStatus({ usage: totalUsage });
								}
								for (let i = msgs.length - 1; i >= 0; i--) {
									const txt = extractAssistantText(msgs[i]);
									if (txt) { flushAssistantOut(txt); break; }
								}
								noteEvent("agent end", true, true);
							} else if (t === "message_update") {
								const now = Date.now();
								if (now - lastStatusFlush >= 2000) {
									lastStatusFlush = now;
									saveStatus({ last_event_at: new Date(now).toISOString(), last_event: lastEvent || "streaming" });
								}
							}
							return;
						}
					} catch {}
				}
				if (sawJson) {
					noteEvent(`non-json stdout ignored (${line.length}B)`, true, false);
					return;
				}
				const prefix = opts.passHeader && !wrotePassHeader ? opts.passHeader : "";
				if (prefix) wrotePassHeader = true;
				appendFileSync(opts.outPath, `${prefix}${line}\n`);
				noteEvent("output", false, false);
			};

			const resetStallTimer = () => {
				if (opts.stallTimeoutMs <= 0 || exited || settled) return;
				if (stallTimer) clearTimeout(stallTimer);
				stallTimer = setTimeout(() => {
					if (exited || settled) return;
					stalled = true;
					timedOut = true;
					const secs = Math.max(1, Math.round(opts.stallTimeoutMs / 1000));
					stallReason = `Stalled for ${secs}s with no output${lastEvent ? ` (last: ${lastEvent})` : ""}`;
					logLine(stallReason);
					if (pgid > 0) {
						killSafe(-pgid, "SIGTERM");
						stallEscalation = sigkill(pgid);
					}
				}, opts.stallTimeoutMs);
				stallTimer.unref();
			};

			const clearTimers = () => {
				if (timeoutTimer) clearTimeout(timeoutTimer);
				if (timeoutEscalation) clearTimeout(timeoutEscalation);
				if (stallTimer) clearTimeout(stallTimer);
				if (stallEscalation) clearTimeout(stallEscalation);
				if (closeGuard) clearTimeout(closeGuard);
				if (signalEscalationTimer) {
					clearTimeout(signalEscalationTimer);
					signalEscalationTimer = null;
				}
			};

			const finish = (errMsg?: string) => {
				if (settled) return;
				settled = true;
				clearTimers();
				if (!discardingLine && lineBytes > 0) {
					const rem = Buffer.concat(lineChunks).toString("utf8");
					lineChunks = [];
					lineBytes = 0;
					handleLine(rem);
				}
				child.stdout?.destroy();
				child.stderr?.destroy();
				if (pgid > 0) killSafe(-pgid, "SIGKILL");
				activeChildPgid = 0;
				saveStatus({ child_pid: "" });
				if (errMsg) resolveRun({ code: 127, signal: null, timedOut, stalled, stallReason, ...(spinInfo ? { spin: spinInfo } : {}), error: errMsg });
				else resolveRun({ code: exitCode ?? (exitSignal ? 1 : 0), signal: exitSignal, timedOut, stalled, stallReason, ...(spinInfo ? { spin: spinInfo } : {}) });
			};

			child.stdout?.on("data", (chunk: Buffer) => {
				if (settled) return;
				resetStallTimer();
				let offset = 0;
				while (offset < chunk.length) {
					const nl = chunk.indexOf(0x0a, offset);
					if (discardingLine) {
						if (nl === -1) return;
						discardingLine = false;
						offset = nl + 1;
						continue;
					}
					const end = nl === -1 ? chunk.length : nl;
					const segLen = end - offset;
					if (lineBytes + segLen > MAX_LINE_BYTES) {
						lineChunks = [];
						lineBytes = 0;
						discardingLine = nl === -1;
						noteEvent(`truncated oversized jsonl line (>${Math.round(MAX_LINE_BYTES / (1024 * 1024))}MiB)`, true, true);
						if (nl === -1) return;
						offset = nl + 1;
						continue;
					}
					if (segLen > 0) {
						lineChunks.push(chunk.subarray(offset, end));
						lineBytes += segLen;
					}
					if (nl !== -1) {
						const full = lineBytes > 0 ? Buffer.concat(lineChunks).toString("utf8") : "";
						lineChunks = [];
						lineBytes = 0;
						handleLine(full);
						offset = nl + 1;
					} else {
						break;
					}
				}
			});

			child.stderr?.on("data", (chunk: Buffer) => {
				if (settled) return;
				resetStallTimer();
				try {
					appendFileSync(opts.errPath, chunk);
				} catch {}
			});

			if (stopping) signalChild(pgid);

			const effectiveTimeout = Math.max(1, opts.timeoutMs);
			timeoutTimer = setTimeout(() => {
				if (exited || settled) return;
				timedOut = true;
				logLine("overall max-time deadline reached");
				if (pgid > 0) {
					killSafe(-pgid, "SIGTERM");
					timeoutEscalation = sigkill(pgid);
				}
			}, effectiveTimeout);
			timeoutTimer.unref();

			resetStallTimer();

			child.once("error", err => {
				exited = true;
				finish(err.message);
			});

			child.once("exit", (code, signal) => {
				exited = true;
				exitCode = code;
				exitSignal = signal;
				clearTimers();
				if (pgid > 0) killSafe(-pgid, "SIGKILL");
				activeChildPgid = 0;
				closeGuard = setTimeout(() => finish(), 1500);
				closeGuard.unref();
				saveStatus({ child_pid: "" });
			});

			child.once("close", () => {
				finish();
			});
		});
	};

	const ompBin = process.env.OMP_HELPER_BIN || "omp";
	let ompPass = 0;

	const runOmpPass = async (prompt: string, label: string, timeoutMs?: number) => {
		ompPass += 1;
		const append = ompPass > 1;
		const passHeader = append ? `\n=== pass ${ompPass} (${label}) ===\n` : "";
		const stallSec = typeof job.stall_timeout === "number" ? job.stall_timeout : 600;
		return await runStreamingOmp(ompBin, buildOmpArgs(prompt), {
			cwd: job.cwd,
			env: jobOmpEnv(),
			timeoutMs: timeoutMs !== undefined ? timeoutMs : remainingMs(),
			stallTimeoutMs: stallSec > 0 ? stallSec * 1000 : 0,
			spinLimit: spinLimitForJob(),
			outPath: join(h, "out"),
			errPath: join(h, "err"),
			logPath: join(h, "log"),
			passHeader,
			append,
		});
	};

	const runCheckLoop = async (): Promise<{ status: "passed"; checkFile: string } | { status: "killed" } | { status: "timeout"; summary?: string } | { status: "omp_failed"; code: number } | { status: "spin_failed"; spin: SpinInfo } | { status: "check_failed"; summary: string }> => {
		const diffLimit = job.max_diff_lines || 0;
		let diffCheck: { lines: number; files: string[]; stat: string } | undefined;
		const block = (summary: string, output: string) => {
			if (job.check && lastCheckReceipt && lastCheckReceipt.exit_code !== 0) runtimeReasons.push("gate_failed");
			if (diffLimit > 0 && diffCheck && diffCheck.lines > diffLimit) runtimeReasons.push("diff_budget_exceeded");
			if (!runtimeReasons.some(r => r === "gate_failed" || r === "diff_budget_exceeded")) runtimeReasons.push(diffLimit > 0 && diffCheck && diffCheck.lines > diffLimit ? "diff_budget_exceeded" : "gate_failed");
			appendFileSync(join(h, "out"), `\n=== ${summary} ===\n${tailText(output, 4000) || "(no output)"}\n`);
			return { status: "check_failed" as const, summary };
		};
		while (true) {
			if (stopping) return { status: "killed" };
			const rem = remainingMs();
			if (rem <= 0) return { status: "timeout" };
			let failure = "";
			let failureOutput = "";
			diffCheck = undefined;
			if (job.check) {
				const checkOutPath = join(h, "check.out");
				const cappedByMaxTime = rem <= job.check_timeout * 1000;
				const checkTimeoutMs = cappedByMaxTime ? rem : job.check_timeout * 1000;
				const res = await runDetached("sh", ["-c", job.check], { cwd: job.cwd, env: childCleanEnv(), timeoutMs: checkTimeoutMs, outPath: checkOutPath });
				const checkOutput = readRaw(checkOutPath).trim();
				if (stopping) return { status: "killed" };
				if (res.code === 0 && !res.timedOut) {
					const checkFile = join(h, "check-last.txt");
					writeAtomic(checkFile, `command: ${job.check}\nexit_code: 0\n\n${tailText(checkOutput, 40000)}\n`);
					lastCheckReceipt = { cmd: job.check, exit_code: 0, rounds: st.check_rounds, artifact: checkFile };
				} else {
					if ((res.timedOut && cappedByMaxTime) || remainingMs() <= 0) {
						lastCheckReceipt = { cmd: job.check, exit_code: 124, rounds: st.check_rounds, artifact: checkOutPath };
						return { status: "timeout" };
					}
					const reason = res.timedOut ? `timed out after ${job.check_timeout}s` : `exit code ${res.code}`;
					failure = `gate failed (${reason}): ${job.check}`;
					failureOutput = checkOutput;
					lastCheckReceipt = { cmd: job.check, exit_code: res.timedOut ? 124 : res.code, rounds: st.check_rounds, artifact: checkOutPath };
				}
			}
			if (diffLimit > 0) {
				const wt = job.worktree || job.cwd;
				const base = job.base_sha || st.base_sha || "";
				diffCheck = worktreeDiffLines(wt, base, h);
				if (lastCheckReceipt) lastCheckReceipt = { ...lastCheckReceipt, diff_lines: diffCheck.lines };
				if (diffCheck.lines > diffLimit) {
					const msg = `diff budget exceeded: ${diffCheck.lines} lines > ${diffLimit}`;
					failure = failure ? `${failure}; ${msg}` : msg;
					const detail = `${msg}${diffCheck.stat ? ` (${diffCheck.stat})` : ""}${diffCheck.files.length ? `\nfiles: ${diffCheck.files.slice(0, 20).join(", ")}` : ""}`;
					failureOutput = [failureOutput, detail].filter(Boolean).join("\n");
				}
			}
			if (!failure) return { status: "passed", checkFile: join(h, "check-last.txt") };
			if (st.check_rounds >= job.check_rounds) return block(failure, failureOutput);
			const budget = remainingMs() - gateReserveMs;
			if (stopping) return { status: "killed" };
			if (budget <= 0) return block(`${failure} (no time budget left for fix pass)`, failureOutput);
			saveStatus({ check_rounds: st.check_rounds + 1 });
			if (stopping) return { status: "killed" };
			const fixPrompt = [
				"Original task:",
				job.task,
				"",
				`The verification failed (fix pass ${st.check_rounds} of ${job.check_rounds}):`,
				failure,
				...(job.check ? [`Command: ${job.check}`] : []),
				"",
				"Output (tail):",
				tailText(failureOutput, 4000) || "(no output)",
				"",
				"Fix the root cause so verification passes, then stop.",
			].join("\n");
			const fixRes = await runOmpPass(fixPrompt, `check-fix ${st.check_rounds}`, Math.max(1, budget));
			if (stopping) return { status: "killed" };
			if (fixRes.spin) return { status: "spin_failed", spin: fixRes.spin };
			if (fixRes.timedOut && remainingMs() <= 0) return { status: "timeout", summary: fixRes.stallReason };
			if (!fixRes.timedOut && fixRes.code !== 0) return { status: "omp_failed", code: fixRes.code || 1 };
		}
	};

	const main = async () => {
		if (stopping) {
			finalize("killed", "killed");
			process.exit(0);
		}
		if (remainingMs() <= 0) {
			finalize("timeout", "124", { summary: `Exceeded --max-time ${job.max_time}s` });
			process.exit(0);
		}
		if (isWorkDomain(bot, helperDomain) && isStencilModel(helperModel)) {
			finalize("failed", "2", { summary: `domain work / CU-Bot may not use stencil model "${helperModel}"` });
			process.exit(0);
		}

		const initRes = await runOmpPass(job.task, "initial");
		if (stopping) {
			finalize("killed", "killed");
			process.exit(0);
		}
		if (initRes.spin) {
			spinReceipt = initRes.spin;
			runtimeReasons.push(`spin_detected:${initRes.spin.detail}`);
			finalize("failed", "1", { summary: `spin detected: ${initRes.spin.detail}` });
			process.exit(0);
		}
		if (initRes.timedOut || remainingMs() <= 0) {
			finalize("timeout", "124", { summary: initRes.stallReason || `Exceeded --max-time ${job.max_time}s` });
			process.exit(0);
		}
		if (initRes.code !== 0) {
			const rcStr = String(initRes.code || 1);
			finalize("failed", rcStr, { summary: initRes.error ? `omp error: ${initRes.error}` : `omp exited ${rcStr}` });
			process.exit(0);
		}

		if (job.check || (job.max_diff_lines || 0) > 0) {
			const cr = await runCheckLoop();
			if (cr.status === "killed") {
				finalize("killed", "killed");
				process.exit(0);
			}
			if (cr.status === "timeout") {
				finalize("timeout", "124", { summary: cr.summary || `Exceeded --max-time ${job.max_time}s` });
				process.exit(0);
			}
			if (cr.status === "omp_failed") {
				const rcStr = String(cr.code || 1);
				finalize("failed", rcStr, { summary: `omp fix pass exited ${rcStr}` });
				process.exit(0);
			}
			if (cr.status === "spin_failed") {
				spinReceipt = cr.spin;
				runtimeReasons.push(`spin_detected:${cr.spin.detail}`);
				finalize("failed", "1", { summary: `spin detected: ${cr.spin.detail}` });
				process.exit(0);
			}
			if (cr.status === "check_failed") {
				finalize("check_failed", "1", { summary: cr.summary });
				process.exit(0);
			}
		}

		if (job.score_cmd) {
			const scoreOutPath = join(h, "score.out");
			const scoreRem = remainingMs();
			if (scoreRem > 0) {
				const scoreTimeoutMs = Math.min(job.check_timeout * 1000, Math.max(1000, scoreRem));
				const scoreRes = await runDetached("sh", ["-c", job.score_cmd], { cwd: job.cwd, env: childCleanEnv(), timeoutMs: scoreTimeoutMs, outPath: scoreOutPath });
				if (stopping) {
					finalize("killed", "killed");
					process.exit(0);
				}
				if (scoreRes.code === 0 && !scoreRes.timedOut) scoreValue = parseScoreOutput(readRaw(scoreOutPath));
			}
			if (scoreValue === null) runtimeReasons.push("score_invalid");
			else if (!Number.isFinite(scoreValue)) {
				scoreValue = null;
				runtimeReasons.push("score_invalid");
			}
		}

		finalize("done", "0");
		process.exit(0);
	};

	try {
		await main();
	} catch (err) {
		if (activeChildPgid > 0) killSafe(-activeChildPgid, "SIGKILL");
		const msg = err instanceof Error ? err.message : String(err);
		try {
			appendFileSync(join(h, "err"), `\nsupervisor error: ${msg}\n`);
		} catch {}
		finalize("failed", "1", { summary: `supervisor error: ${msg}` });
		process.exit(1);
	}
} else if (cmd === "rank") {
	let swarm = "";
	let top = 3;
	let jsonOut = false;
	let scoreDirOverride = "";
	for (let i = 0; i < cmdArgs.length; i++) {
		const a = cmdArgs[i];
		const eq = a.indexOf("=");
		const flag = eq > 0 ? a.slice(0, eq) : a;
		if (flag === "--top") {
			const val = eq > 0 ? a.slice(eq + 1) : cmdArgs[++i];
			if (val === undefined) fail("--top requires a value");
			top = parseIntClamped(val, "--top", 1, 10000);
			continue;
		}
		if (flag === "--score-dir" || flag === "--dir") {
			const val = eq > 0 ? a.slice(eq + 1) : cmdArgs[++i];
			if (val !== "min" && val !== "max") fail(`--score-dir must be min or max (got "${val}")`);
			scoreDirOverride = val;
			continue;
		}
		if (a === "--json") {
			jsonOut = true;
			continue;
		}
		if (a.startsWith("-")) fail(usage);
		if (swarm) fail(usage);
		swarm = a;
	}
	if (!swarm) fail(usage);
	if (!/^[A-Za-z0-9._-]+$/.test(swarm) || swarm.startsWith(".")) fail(`bad swarm id "${swarm}"`);
	const matched: { receipt: WorkerReceipt; receiptPath: string }[] = [];
	for (const n of jobs()) {
		const hp = join(home, n, "receipt.json");
		const r = readJson<WorkerReceipt>(hp);
		if (!r) continue;
		const st = readJson<JobStatus>(join(home, n, "status.json"));
		const sw = r.swarm || st?.swarm || "";
		if (sw === swarm) matched.push({ receipt: r, receiptPath: hp });
	}
	let scoreDir: "min" | "max" = scoreDirOverride === "max" ? "max" : "min";
	if (!scoreDirOverride) {
		const withDir = matched.find(m => m.receipt.score_dir === "max" || m.receipt.score_dir === "min");
		if (withDir?.receipt.score_dir) scoreDir = withDir.receipt.score_dir;
	}
	const eligible: { receipt: WorkerReceipt; receiptPath: string }[] = [];
	for (const m of matched) {
		const r = m.receipt;
		const gateOk = !r.check || r.check.exit_code === 0;
		const scored = typeof r.score === "number" && Number.isFinite(r.score);
		if (r.promotable === true && r.state === "done" && gateOk && scored) eligible.push(m);
	}
	eligible.sort((a, b) => {
		const sa = a.receipt.score as number;
		const sb = b.receipt.score as number;
		const cmp = scoreDir === "max" ? sb - sa : sa - sb;
		return cmp !== 0 ? cmp : a.receipt.name.localeCompare(b.receipt.name);
	});
	const entry = (m: { receipt: WorkerReceipt; receiptPath: string }, idx: number) => ({
		rank: idx + 1,
		name: m.receipt.name,
		score: m.receipt.score as number,
		state: m.receipt.state,
		promotable: m.receipt.promotable,
		commit: Boolean(m.receipt.commit),
		base_sha: m.receipt.base_sha || "",
		head_sha: m.receipt.head_sha || "",
		diff_stat: m.receipt.diff_stat || "",
		touched: m.receipt.touched || [],
		worktree: m.receipt.worktree || "",
		worktree_cleaned: Boolean(m.receipt.worktree_cleaned),
		check_exit: m.receipt.check ? m.receipt.check.exit_code : null,
		block_reasons: m.receipt.block_reasons || [],
		receipt: m.receiptPath,
	});
	const leaderboard = eligible.map(entry);
	const winners = leaderboard.slice(0, top);
	const filteredOut = matched.length - eligible.length;
	if (jsonOut) {
		console.log(
			JSON.stringify(
				{
					swarm,
					score_dir: scoreDir,
					top,
					total: matched.length,
					promotable: eligible.length,
					filtered_out: filteredOut,
					leaderboard,
					winners,
				},
				null,
				2,
			),
		);
	} else if (!leaderboard.length) {
		console.log(`Swarm ${swarm}: no promotable scored candidates (${matched.length} receipts, score_dir=${scoreDir}).`);
	} else {
		console.log(`Swarm ${swarm} leaderboard (score_dir=${scoreDir}, ${leaderboard.length} promotable of ${matched.length} receipts):`);
		for (const row of leaderboard) {
			const diff = row.diff_stat || `${row.touched.length}f`;
			const sha = row.head_sha ? row.head_sha.slice(0, 12) : "(no commit)";
			console.log(`${String(row.rank).padStart(3)}. score=${row.score} ${row.name} ${sha} ${diff} receipt=${row.receipt}`);
		}
		console.log(`Top ${winners.length} winning commit(s):`);
		for (const row of winners) {
			const sha = row.head_sha || "(no commit)";
			console.log(`- ${row.name} score=${row.score} commit=${sha} diff=${row.diff_stat || "(none)"} receipt=${row.receipt}`);
		}
	}
} else if (cmd === "swarm" || cmd === "selfgov") {
	let topic = "";
	let domain = "";
	let maxTasks = 0;
	let maxTasksSet = false;
	const passthrough: string[] = [];
	const startValueFlags = new Set([
		"--cwd",
		"--worktree",
		"--ref",
		"--swarm",
		"--swarm-size",
		"--check",
		"--check-rounds",
		"--check-timeout",
		"--gate",
		"--gate-rounds",
		"--max-diff-lines",
		"--spin-limit",
		"--resume-from",
		"--score-cmd",
		"--score-dir",
		"--max-time",
		"--stall-timeout",
		"--class",
		"--timeout",
		"--workstream",
	]);
	let budgetSec = 3600;
	let timeoutSec = 0;
	let jobClass = "";
	let idleWaitSec = 0;
	let model = "";
	let review = true;
	for (let i = 0; i < cmdArgs.length; i++) {
		const a = cmdArgs[i];
		const eq = a.indexOf("=");
		const flag = eq > 0 ? a.slice(0, eq) : a;
		if (a === "--no-review") {
			review = false;
			continue;
		}
		if (flag === "--topic" || flag === "--domain" || flag === "--max-tasks" || flag === "--idle-wait" || flag === "--model") {
			let val = "";
			if (eq > 0) val = a.slice(eq + 1);
			else {
				if (i + 1 >= cmdArgs.length) fail(`${flag} requires a value`);
				val = cmdArgs[++i];
			}
			if (flag === "--topic") topic = val;
			else if (flag === "--domain") domain = val;
			else if (flag === "--model") model = val;
			else if (flag === "--idle-wait") idleWaitSec = parseIntClamped(val, "--idle-wait", 0, 86400);
			else {
				maxTasks = parseIntClamped(val, "--max-tasks", 1, 100000);
				maxTasksSet = true;
			}
			continue;
		}
		if (a === "--") fail(usage);
		if (a.startsWith("-")) {
			passthrough.push(a);
			if (startValueFlags.has(flag)) {
				let val = "";
				if (eq > 0) val = a.slice(eq + 1);
				else {
					if (i + 1 >= cmdArgs.length) fail(`${flag} requires a value`);
					val = cmdArgs[++i];
					passthrough.push(val);
				}
				const secs = Number.parseInt(val, 10);
				if (flag === "--max-time" && secs > 0) budgetSec = secs;
				else if (flag === "--timeout" && secs > 0) timeoutSec = secs;
				else if (flag === "--class") jobClass = val;
			}
			continue;
		}
		fail(`swarm: unexpected argument "${a}"`);
	}
	if (!topic) fail("swarm requires --topic");
	if (domain !== "personal" && domain !== "work") fail("--domain must be personal or work");
	if (!topicAllowedForDomain(domain, topic)) fail(`domain ${domain} may not claim tasks on topic ${topic}`);
	if (!maxTasksSet) fail("swarm requires --max-tasks N");
	if (timeoutSec) budgetSec = timeoutSec;
	else if (jobClass === "mechanical") budgetSec = 300;
	else if (jobClass === "deep") budgetSec = 1500;
	const jobWaitSec = budgetSec + 120;
	const peerEnv: Record<string, string | undefined> = { ...process.env, OMP_BOT_STATE: STATE, OMP_BOT_HELPER_DOMAIN: domain };
	const inherited = (process.env.OMP_BOT_HELPER_MODEL || "").trim() || /modelRoles"?\s*:\s*\{?[^}]*?\bdefault"?\s*:\s*"?([^",}\s]+)/.exec(read(join(homedir(), ".omp", "agent", "config.yml")))?.[1] || "";
	if (model) {
		if (isWorkDomain(bot, domain) && isStencilModel(model)) fail(`domain work / CU-Bot may not use stencil model "${model}"`);
		peerEnv.OMP_BOT_HELPER_MODEL = model;
	} else if (inherited.startsWith("agy/") || (isWorkDomain(bot, domain) && isStencilModel(inherited))) {
		peerEnv.OMP_BOT_HELPER_MODEL = DEEPSEEK_SWARM_PRIMARY;
	}
	const maxRetries = 2;
	const holder = makeUlid();
	let completed = 0;
	let idleSince = 0;
	const runSwarm = async () => {
		while (completed < maxTasks) {
			const postsAnswer = await boardCall({ op: "read", topic, limit: 200 });
			if (!postsAnswer.ok) throw new Error(`board read failed: ${boardErr(postsAnswer)}`);
			const claimsAnswer = await boardCall({ op: "read", claims: true, topic, holder_id: holder, limit: 500 });
			if (!claimsAnswer.ok) throw new Error(`board claims failed: ${boardErr(claimsAnswer)}`);
			const doneUnits = new Set<string>();
			const activeUnits = new Set<string>();
			const now = Date.now();
			for (const row of Array.isArray(claimsAnswer.claims) ? (claimsAnswer.claims as Record<string, unknown>[]) : []) {
				const unit = typeof row.unit === "string" ? row.unit : "";
				if (!unit) continue;
				if (Number(row.done) === 1) doneUnits.add(unit);
				else if (Number(row.lease_until) > now) activeUnits.add(unit);
			}
			const posts = (Array.isArray(postsAnswer.posts) ? (postsAnswer.posts as Record<string, unknown>[]) : [])
				.filter(p => p && p.topic === topic && typeof p.id === "string" && typeof p.body === "string")
				.slice()
				.sort((a, b) => Number(a.seq) - Number(b.seq));
			const failures = new Map<string, number>();
			for (const post of posts) {
				if (/^\[(swarm|selfgov)\] .*\bstate=(?!done\b)/.test(String(post.body)) && post.reply_to) failures.set(String(post.reply_to), (failures.get(String(post.reply_to)) || 0) + 1);
			}
			let picked: Record<string, unknown> | undefined;
			let pickedUnit = "";
			let pickedEpoch = 0;
			for (const post of posts) {
				const body = String(post.body).trimStart();
				if (["[swarm]", "[selfgov]", "[note]", "[review]"].some(tag => body.startsWith(tag))) continue;
				if (body.startsWith("[review-req]") && body.includes(`author=${holder}`)) continue;
				if ((failures.get(String(post.id)) || 0) > maxRetries) continue;
				const unit = `${topic}:${String(post.id)}`;
				if (doneUnits.has(unit) || activeUnits.has(unit)) continue;
				const claimed = await boardCall({ op: "claim", topic, unit, holder_id: holder, ttl_ms: 600000 });
				if (!claimed.ok) throw new Error(`board claim failed: ${boardErr(claimed)}`);
				if (claimed.acquired !== true) continue;
				picked = post;
				pickedUnit = unit;
				pickedEpoch = Number(claimed.epoch) || 0;
				break;
			}
			if (!picked) {
				if (!idleSince || activeUnits.size) idleSince = Date.now();
				if (Date.now() - idleSince >= idleWaitSec * 1000) break;
				await sleep(500);
				continue;
			}
			idleSince = 0;
			const taskId = String(picked.id);
			const jobName = `swarm-${process.pid}-${completed + 1}`;
			const taskBody = String(picked.body).trim();
			const budgetNote = `[budget] Hard limit ${budgetSec}s. At ${Math.floor(budgetSec * 0.75)}s wrap up: commit/flush deliverables and report before SIGTERM.`;
			const startRes = spawnSync(process.execPath, [resolve(process.argv[1]), "--bot", bot, "start", ...passthrough, jobName, `${taskBody}\n\n${budgetNote}`], {
				cwd: process.cwd(),
				env: peerEnv,
				encoding: "utf8",
			});
			if (startRes.status !== 0) throw new Error(`start failed: ${(startRes.stderr || startRes.stdout || "").trim()}`);
			const jh = join(home, jobName);
			const waitDeadline = Date.now() + jobWaitSec * 1000;
			let lastRenew = Date.now();
			let receipt: WorkerReceipt | undefined;
			while (Date.now() < waitDeadline) {
				const st = readStatus(jh);
				if (st && isTerminal(st.state) && existsSync(join(jh, "receipt.json"))) {
					receipt = readJson<WorkerReceipt>(join(jh, "receipt.json"));
					break;
				}
				if (Date.now() - lastRenew > 30000) {
					try {
						const renewed = await boardCall({ op: "claim", topic, unit: pickedUnit, holder_id: holder, epoch: pickedEpoch, ttl_ms: 600000 });
						if (!renewed.ok) throw new Error(boardErr(renewed));
						lastRenew = Date.now();
					} catch (err) {
						console.error(`swarm: lease renewal failed for ${pickedUnit}: ${err instanceof Error ? err.message : String(err)}`);
						lastRenew = Date.now() - 25000;
					}
				}
				await sleep(100);
			}
			if (!receipt) throw new Error(`helper job ${jobName} did not finish`);
			const reasons = receipt.block_reasons?.length ? receipt.block_reasons.join(",") : "none";
			const scoreTag = typeof receipt.score === "number" ? String(receipt.score) : "none";
			const out = read(join(jh, "out"));
			const summary = (receipt.summary || out.split("\n").filter(Boolean).pop() || "").replace(/\s+/g, " ").slice(0, 200);
			const reply = async (body: string) => {
				const posted = await boardCall({ op: "post", topic, body, reply_to: taskId });
				if (!posted.ok) throw new Error(`board post failed: ${boardErr(posted)}`);
			};
			await reply([
				`[swarm] job=${jobName} state=${receipt.state} rc=${receipt.rc} promotable=${receipt.promotable ? "true" : "false"} score=${scoreTag} block=${reasons}`,
				`summary=${summary}`,
				`commit=${receipt.head_sha || ""}`,
				`diff=${receipt.diff_stat || ""}`,
				`receipt=${join(jh, "receipt.json")}`,
			].join("\n"));
			const ok = receipt.state === "done";
			if (ok && taskBody.startsWith("[review-req]")) {
				const simplify = /^\s*SIMPLIFY:\s*([\s\S]+)$/m.exec(out)?.[1].trim().slice(0, 1500);
				await reply(simplify ? `[review] SIMPLIFY: ${simplify}` : "[review] PASS");
				if (simplify) await reply(`[simplify] ${taskBody.split("\n")[0].replace("[review-req] ", "")}\nApply only these simplifications, then commit. No new features.\n${simplify}`);
			} else if (review && receipt.commit && !taskBody.startsWith("[simplify]")) {
				await reply([
					`[review-req] author=${holder} task=${taskId}`,
					"Simplicity review only; do not edit. Is this over-engineered? What can be deleted or simplified (least code, least deps)?",
					"End with exactly one line: PASS or SIMPLIFY: <concrete deletions>.",
					`commit=${receipt.head_sha || ""} diff=${receipt.diff_stat || ""}`,
					`task: ${taskBody.slice(0, 500)}`,
				].join("\n"));
			}
			const fails = (failures.get(taskId) || 0) + (ok ? 0 : 1);
			const done = ok || fails > maxRetries;
			const released = await boardCall({ op: "release", topic, unit: pickedUnit, holder_id: holder, epoch: pickedEpoch, done });
			if (!released.ok) throw new Error(`board release failed: ${boardErr(released)}`);
			completed += 1;
			console.log(`swarm: ${pickedUnit} -> ${receipt.state}${ok ? "" : done ? " (blocked)" : ` (retry ${fails}/${maxRetries})`}`);
		}
		console.log(`swarm: completed ${completed} task(s) on ${topic} (domain=${domain})`);
	};
	try {
		await runSwarm();
	} catch (err) {
		fail(err instanceof Error ? err.message : String(err));
	}
} else if (cmd === "report") {
	const [name] = cmdArgs;
	if (!name) fail(usage);
	report(at(name));
} else if (cmd === "reap") {
	for (const n of jobs()) {
		const h = join(home, n);
		const pidStr = read(join(h, "pid"));
		if (!pidStr || liveId(pidStr)) continue;
		const st = readStatus(h);
		if (read(join(h, "pid")) !== pidStr) continue;
		if (st) {
			if (!isTerminal(st.state)) {
				const cpid = liveId(st.child_pid || "");
				if (cpid > 0) killGroupSafe(cpid, "SIGKILL");
				writeStatus(h, {
					...st,
					state: "lost",
					child_pid: "",
					finished_at: new Date().toISOString(),
					rc: "lost",
				});
				writeFileSync(join(h, "rc"), "lost");
				reapChildren(dir, st.run_id);
				report(h);
			}
		} else if (!read(join(h, "rc"))) {
			if (read(join(h, "pid")) !== pidStr) continue;
			writeFileSync(join(h, "rc"), "lost");
			report(h);
		}
	}
	writeSwarmStatus(dir);
} else if (cmd === "watchdog") {
	let allBots = false;
	let grace = 60;
	let orphanGrace = 45;
	let jsonOut = false;
	for (let i = 0; i < cmdArgs.length; i++) {
		const a = cmdArgs[i];
		if (a === "--all-bots") allBots = true;
		else if (a === "--json") jsonOut = true;
		else if (a === "--grace" || a.startsWith("--grace=")) {
			let v = "";
			if (a === "--grace") {
				if (i + 1 >= cmdArgs.length) fail("--grace requires a value");
				v = cmdArgs[++i];
			} else v = a.slice(8);
			grace = parseIntClamped(v, "--grace", 0, 86400);
		} else if (a === "--orphan-grace" || a.startsWith("--orphan-grace=")) {
			let v = "";
			if (a === "--orphan-grace") {
				if (i + 1 >= cmdArgs.length) fail("--orphan-grace requires a value");
				v = cmdArgs[++i];
			} else v = a.slice(15);
			orphanGrace = parseIntClamped(v, "--orphan-grace", 0, 86400);
		} else fail(`unknown option "${a}"`);
	}
	const botsRoot = join(STATE, "bots");
	const botDirs = allBots
		? existsSync(botsRoot)
			? readdirSync(botsRoot, { withFileTypes: true })
					.filter(e => e.isDirectory())
					.map(e => e.name)
					.sort()
					.map(n => join(botsRoot, n))
					.filter(d => existsSync(join(d, "helper-jobs")))
			: []
		: [dir];
	const results: Record<string, unknown>[] = [];
	for (const botDir of botDirs) {
		for (const name of jobsIn(botDir)) {
			const h = join(botDir, "helper-jobs", name);
			const st = readStatus(h);
			if (!st) continue;
			const hasRc = read(join(h, "rc")).length > 0;
			if (isTerminal(st.state) && hasRc) continue;
			const nowMs = Date.now();
			const spec = readJson<JobSpec>(join(h, "job.json"));
			const startedMs = Date.parse(st.started_at || "");
			const wrapperPid = live(h);
			const childPid = liveChild(h);
			const maxTime = spec?.max_time || 900;
			if (!isTerminal(st.state) && Number.isFinite(startedMs) && startedMs + (maxTime + grace) * 1000 < nowMs) {
				await killPids([wrapperPid, childPid]);
				results.push(markReaped(botDir, h, name, st, "timeout", "124", "deadline_exceeded"));
				continue;
			}
			if (!wrapperPid && !hasRc) {
				if (childPid > 0) await killPids([childPid]);
				results.push(markReaped(botDir, h, name, st, "lost", "lost", "wrapper_dead"));
				continue;
			}
			if (!isTerminal(st.state) && wrapperPid > 0) {
				const ageMs = Number.isFinite(startedMs)
					? nowMs - startedMs
					: (() => {
							try {
								return nowMs - statSync(join(h, "status.json")).mtimeMs;
							} catch {
								return Number.POSITIVE_INFINITY;
							}
						})();
				const outMtime = (() => {
					try {
						return statSync(join(h, "out")).mtimeMs;
					} catch {
						return 0;
					}
				})();
				const idleMs = nowMs - outMtime;
				const descendants = procDescendants(wrapperPid);
				if (
					ageMs >= orphanGrace * 1000 &&
					childPid === 0 &&
					descendants.length === 0 &&
					idleMs >= orphanGrace * 1000
				) {
					await killPids([wrapperPid]);
					results.push(markReaped(botDir, h, name, st, "lost", "lost", "orphan_wrapper"));
				}
			}
		}
		writeSwarmStatus(botDir);
	}
	if (jsonOut) console.log(JSON.stringify(results, null, 2));
	else if (!results.length) console.log("no helpers reaped");
	else for (const r of results) console.log(`reaped ${r.bot}/${r.job}: ${r.reason} -> ${r.state} (rc ${r.rc})`);
} else if (cmd === "list") {
	let jsonMode = false;
	for (const a of cmdArgs) {
		if (a === "--json") jsonMode = true;
		else fail(`unknown option "${a}"`);
	}
	const names = jobs();
	if (jsonMode) {
		const rows = names.map(n => {
			const h = join(home, n);
			const st = readStatus(h);
			return st ? { ...st, name: st.name || n } : legacyStatus(h, n);
		});
		console.log(JSON.stringify(rows, null, 2));
	} else {
		if (!names.length) console.log("no helpers");
		for (const n of names) {
			const h = join(home, n);
			const taskLine = read(join(h, "task")).split("\n")[0].slice(0, 80);
			console.log(`${n}\t${stateLabel(h)}\t${taskLine}`);
		}
	}
} else if (cmd === "say") {
	const [name, ...words] = cmdArgs;
	const text = stepText(words.join(" "));
	const ident = live(at(name || fail(usage))) ? read(join(at(name), "pid")).trim() : fail(`${name} is not running`);
	const row = read(WORKSTREAMS).split("\n").find(line => line.includes(` | running | ${bot}/${name} ${ident}`));
	if (!row) fail(`${name} was started without --workstream`);
	else appendFileSync(WORKSTREAMS, `\n${row.split(" | ")[0]} | running | ${bot}/${name} ${ident} | ${text}`);
} else if (cmd === "tail") {
	const [name] = cmdArgs;
	if (!name) fail(usage);
	const h = at(name);
	const out = read(join(h, "out"));
	const log = read(join(h, "log"));
	const err = read(join(h, "err"));
	if (live(h)) {
		const parts: string[] = [];
		if (log) parts.push(log.slice(-3000));
		if (out) parts.push(`--- output ---\n${out.slice(-2000)}`);
		else if (!log && err) parts.push(err.slice(-2000));
		console.log(parts.join("\n") || "(no output yet)");
	} else {
		console.log(out.slice(-4000) || log.slice(-4000) || err.slice(-4000) || "(no output yet)");
	}
} else if (cmd === "kill") {
	const [name] = cmdArgs;
	if (!name) fail(usage);
	const h = at(name);
	const pid = live(h);
	const st = readStatus(h);
	const orphanChildId = !pid && st ? st.child_pid || "" : "";
	const orphanChildPid = orphanChildId ? liveId(orphanChildId) : 0;
	if (!pid && !orphanChildPid) fail(`${name} is not running`);
	if (pid && st) {
		killSafe(pid, "SIGTERM");
		for (let i = 0; i < 50 && live(h); i++) await sleep(100);
		if (live(h)) {
			const latest = readStatus(h) || st;
			const cpid = liveId(latest.child_pid || "");
			if (cpid > 0) killGroupSafe(cpid, "SIGKILL");
			killSafe(-pid, "SIGKILL");
			killSafe(pid, "SIGKILL");
			for (let i = 0; i < 20 && live(h); i++) await sleep(50);
		}
		const after = readStatus(h);
		if (after && after.run_id === st.run_id && !isTerminal(after.state)) {
			const cpid = liveId(after.child_pid || "");
			if (cpid > 0) {
				killGroupSafe(cpid, "SIGKILL");
				for (let i = 0; i < 20 && liveId(after.child_pid || ""); i++) await sleep(50);
			}
			killed(h, after);
		}
	} else if (orphanChildPid > 0 && st) {
		killGroupSafe(orphanChildPid, "SIGTERM");
		for (let i = 0; i < 50 && liveId(orphanChildId); i++) await sleep(100);
		if (liveId(orphanChildId)) {
			killGroupSafe(orphanChildPid, "SIGKILL");
			for (let i = 0; i < 20 && liveId(orphanChildId); i++) await sleep(50);
		}
		const after = readStatus(h);
		if (after && after.run_id === st.run_id) {
			if (!killed(h, after) && after.child_pid) writeStatus(h, { ...after, child_pid: "" });
		}
	} else {
		killSafe(-pid, "SIGTERM");
		for (let i = 0; i < 50 && live(h); i++) await sleep(100);
		if (live(h)) {
			killSafe(-pid, "SIGKILL");
			for (let i = 0; i < 20 && live(h); i++) await sleep(50);
		}
		if (!read(join(h, "rc"))) {
			writeFileSync(join(h, "rc"), "killed");
			report(h);
		}
	}
	if (st) reapChildren(dir, st.run_id);
	writeSwarmStatus(dir);
	console.log(`Stopped ${name}; a note with its partial output follows.`);
} else if (cmd === "clean") {
	let name = "";
	let swarm = "";
	let force = false;
	for (let i = 0; i < cmdArgs.length; i++) {
		const a = cmdArgs[i];
		if (a === "--force") force = true;
		else if (a === "--swarm") {
			if (i + 1 >= cmdArgs.length) fail("--swarm requires a value");
			swarm = cmdArgs[++i];
		} else if (a.startsWith("--swarm=")) swarm = a.slice(8);
		else if (a.startsWith("-")) fail(`unknown option "${a}"`);
		else if (!name) name = a;
		else fail(usage);
	}
	if ((name && swarm) || (!name && !swarm)) fail(usage);
	const cleanOne = (targetName: string, strict: boolean) => {
		const h = at(targetName);
		if (!existsSync(h)) {
			if (strict) fail(`${targetName} does not exist`);
			return;
		}
		if (live(h) || liveChild(h)) {
			if (strict) fail(`${targetName} is still running`);
			console.log(`skip ${targetName}: still running`);
			return;
		}
		const st = readStatus(h);
		if (!st || !st.worktree) {
			if (strict) console.log(`Nothing to clean for ${targetName} (no worktree recorded).`);
			return;
		}
		if (!st.repo || !existsSync(st.repo)) {
			if (strict) fail(`cannot clean worktree ${st.worktree}: repo "${st.repo}" not found`);
			console.log(`skip ${targetName}: repo "${st.repo}" not found`);
			return;
		}
		if (pathExists(st.worktree)) {
			const rm = git(st.repo, ["worktree", "remove", ...(force ? ["--force"] : []), "--", st.worktree]);
			if (rm.status !== 0) {
				if (force && lstatSync(st.worktree).isSymbolicLink()) {
					rmSync(st.worktree, { recursive: true, force: true });
				} else {
					if (strict) fail(`git worktree remove failed: ${(rm.stderr || rm.stdout || "").trim()}`);
					console.log(`skip ${targetName}: git worktree remove failed: ${(rm.stderr || rm.stdout || "").trim()}`);
					return;
				}
			}
		}
		git(st.repo, ["worktree", "prune"]);
		cleaned(h, st);
		console.log(`Cleaned worktree for ${targetName}.`);
	};
	if (swarm) {
		if (!/^[A-Za-z0-9._-]+$/.test(swarm) || swarm.startsWith(".")) fail(`bad swarm id "${swarm}"`);
		const targets = jobs().filter(n => readStatus(join(home, n))?.swarm === swarm);
		if (!targets.length) console.log(`No helpers found for swarm ${swarm}.`);
		for (const target of targets) cleanOne(target, false);
	} else {
		cleanOne(name, true);
	}
} else if (cmd === "prune") {
	if (cmdArgs.length > 0) fail(usage);
	const safeReal = (p: string) => {
		try {
			return realpathSync(p);
		} catch {
			return "";
		}
	};
	const livePaths = new Set<string>();
	const trackedByPath = new Map<string, { h: string; st: JobStatus }[]>();
	const candidates = new Set<string>();

	for (const n of jobs()) {
		const h = join(home, n);
		const st = readStatus(h);
		const active = live(h) > 0 || liveChild(h) > 0 || (st ? !isTerminal(st.state) : false);
		if (active) {
			for (const p of [st?.worktree, st?.cwd, read(join(h, "cwd"))]) {
				if (p) {
					const r = safeReal(p);
					if (r) livePaths.add(r);
				}
			}
			continue;
		}
		if (st?.worktree) {
			candidates.add(st.worktree);
			const key = safeReal(st.worktree) || st.worktree;
			const list = trackedByPath.get(key) || [];
			list.push({ h, st });
			trackedByPath.set(key, list);
		}
	}

	const wtRoot = join(dir, "worktrees");
	if (existsSync(wtRoot)) {
		for (const entry of readdirSync(wtRoot).sort()) {
			candidates.add(join(wtRoot, entry));
		}
	}

	let pruned = 0;
	let skipped = 0;
	const seenReal = new Set<string>();
	const clearTracked = (key: string) => {
		for (const rec of trackedByPath.get(key) || []) {
			if (rec.st.worktree) writeStatus(rec.h, { ...rec.st, worktree: "" });
		}
	};

	for (const wt of Array.from(candidates).sort()) {
		if (!pathExists(wt)) {
			for (const rec of trackedByPath.get(wt) || []) {
				if (rec.st.repo && existsSync(rec.st.repo)) git(rec.st.repo, ["worktree", "prune"]);
				writeStatus(rec.h, { ...rec.st, worktree: "" });
			}
			continue;
		}
		let stEntry;
		try {
			stEntry = lstatSync(wt);
		} catch {
			continue;
		}
		if (!stEntry.isDirectory()) {
			console.log(`skip ${wt}: not a real directory`);
			skipped += 1;
			continue;
		}
		const realWt = safeReal(wt);
		if (!realWt) {
			console.log(`skip ${wt}: cannot resolve path`);
			skipped += 1;
			continue;
		}
		if (seenReal.has(realWt)) continue;
		seenReal.add(realWt);

		if (Array.from(livePaths).some(p => p === realWt || p.startsWith(`${realWt}/`))) {
			console.log(`skip ${wt}: owned by active job`);
			skipped += 1;
			continue;
		}
		const gitFile = join(realWt, ".git");
		let gitFileStat;
		try {
			gitFileStat = lstatSync(gitFile);
		} catch {
			console.log(`skip ${wt}: missing .git file`);
			skipped += 1;
			continue;
		}
		if (!gitFileStat.isFile()) {
			console.log(`skip ${wt}: .git is not a regular file`);
			skipped += 1;
			continue;
		}
		const topRes = git(realWt, ["rev-parse", "--show-toplevel"]);
		if (topRes.status !== 0 || safeReal((topRes.stdout || "").trim()) !== realWt) {
			console.log(`skip ${wt}: git toplevel mismatch`);
			skipped += 1;
			continue;
		}
		const commonRes = git(realWt, ["rev-parse", "--path-format=absolute", "--git-common-dir"]);
		if (commonRes.status !== 0 || !(commonRes.stdout || "").trim()) {
			console.log(`skip ${wt}: cannot resolve parent repo`);
			skipped += 1;
			continue;
		}
		const commonDir = resolve((commonRes.stdout || "").trim());
		const tracked = trackedByPath.get(realWt) || trackedByPath.get(wt) || [];
		const parentRepo = resolve(commonDir, "..");
		if (!existsSync(parentRepo) || git(parentRepo, ["rev-parse", "--git-dir"]).status !== 0) {
			console.log(`skip ${wt}: invalid parent repo ${parentRepo}`);
			skipped += 1;
			continue;
		}
		const dirtyRes = git(realWt, ["status", "--porcelain"]);
		if (dirtyRes.status !== 0) {
			console.log(`skip ${wt}: git status failed`);
			skipped += 1;
			continue;
		}
		if ((dirtyRes.stdout || "").trim().length > 0) {
			console.log(`skip ${wt}: dirty working tree`);
			skipped += 1;
			continue;
		}
		let baseRef = "";
		for (const ref of ["refs/heads/main", "refs/heads/master", "refs/remotes/origin/main", "refs/remotes/origin/master"]) {
			if (git(parentRepo, ["rev-parse", "--verify", "--quiet", ref]).status === 0) {
				baseRef = ref;
				break;
			}
		}
		if (!baseRef) {
			console.log(`skip ${wt}: no main/master ref in ${parentRepo}`);
			skipped += 1;
			continue;
		}
		const headRes = git(realWt, ["rev-parse", "HEAD"]);
		const headSha = headRes.status === 0 ? (headRes.stdout || "").trim() : "";
		const unmodifiedAtBase = Boolean(headSha && tracked.length > 0 && tracked.every(rec => rec.st.base_sha && rec.st.base_sha === headSha));
		const mergedRes = unmodifiedAtBase ? { status: 0 } : git(realWt, ["merge-base", "--is-ancestor", "HEAD", baseRef]);
		if (mergedRes.status !== 0) {
			console.log(`skip ${wt}: HEAD not merged into ${baseRef}`);
			skipped += 1;
			continue;
		}
		const rmRes = git(parentRepo, ["worktree", "remove", "--", realWt]);
		if (rmRes.status !== 0) {
			console.log(`skip ${wt}: git worktree remove failed: ${(rmRes.stderr || rmRes.stdout || "").trim()}`);
			skipped += 1;
			continue;
		}
		git(parentRepo, ["worktree", "prune"]);
		clearTracked(realWt);
		clearTracked(wt);
		for (const rec of tracked) cleaned(rec.h, rec.st);
		console.log(`pruned ${wt}`);
		pruned += 1;
	}
	console.log(`Done: ${pruned} pruned, ${skipped} skipped.`);
} else if (cmd === "daemon") {
	let sockPath = process.env.OMP_HELPERD_SOCK || join(process.env.XDG_RUNTIME_DIR || "/tmp", "omp-bot", "helperd.sock");
	let watchdogSec = 30;
	for (let i = 0; i < cmdArgs.length; i++) {
		const a = cmdArgs[i];
		if (a === "--sock") {
			if (i + 1 >= cmdArgs.length) fail("--sock requires a value");
			sockPath = cmdArgs[++i];
		} else if (a.startsWith("--sock=")) sockPath = a.slice(7);
		else if (a === "--watchdog-sec") {
			if (i + 1 >= cmdArgs.length) fail("--watchdog-sec requires a value");
			watchdogSec = parseIntClamped(cmdArgs[++i], "--watchdog-sec", 0, 3600);
		} else if (a.startsWith("--watchdog-sec=")) watchdogSec = parseIntClamped(a.slice(15), "--watchdog-sec", 0, 3600);
		else fail(`unknown option "${a}"`);
	}
	mkdirSync(dirname(sockPath), { recursive: true, mode: 0o700 });
	try {
		rmSync(sockPath, { force: true });
	} catch {}
	const srv = createServer(conn => {
		let buf = "";
		conn.on("data", chunk => {
			buf += chunk.toString("utf8");
			const nl = buf.indexOf("\n");
			if (nl < 0) return;
			try {
				const req = JSON.parse(buf.slice(0, nl)) as {
					bot?: string;
					name?: string;
					run_id?: string;
					cwd?: string;
					env?: Record<string, string | undefined>;
				};
				const rb = String(req.bot || "");
				const rn = String(req.name || "");
				const rid = String(req.run_id || "");
				const rcwd = String(req.cwd || "");
				if (!/^[A-Za-z0-9._-]+$/.test(rb) || rb.startsWith(".") || !/^[A-Za-z0-9._-]+$/.test(rn) || rn.startsWith(".") || !rid) {
					conn.end(`${JSON.stringify({ ok: false, error: "bad request" })}\n`);
					return;
				}
				const jobDir = join(STATE, "bots", rb, "helper-jobs", rn);
				const spec = readJson<JobSpec>(join(jobDir, "job.json"));
				if (!spec || spec.run_id !== rid) {
					conn.end(`${JSON.stringify({ ok: false, error: "run_id mismatch" })}\n`);
					return;
				}
				const pid = spawnRunnerLocal(rb, rn, rid, rcwd || spec.cwd, req.env || process.env);
				conn.end(`${JSON.stringify({ ok: pid > 0, pid })}\n`);
			} catch (err) {
				conn.end(`${JSON.stringify({ ok: false, error: err instanceof Error ? err.message : String(err) })}\n`);
			}
		});
	});
	const shutdown = () => {
		try {
			srv.close();
		} catch {}
		try {
			rmSync(sockPath, { force: true });
		} catch {}
		process.exit(0);
	};
	process.on("SIGTERM", shutdown);
	process.on("SIGINT", shutdown);
	await new Promise<void>((res, rej) => {
		srv.once("error", rej);
		srv.listen(sockPath, () => {
			try {
				chmodSync(sockPath, 0o600);
			} catch {}
			console.log(`omp-bot-helper daemon listening on ${sockPath} (watchdog=${watchdogSec}s)`);
			res();
		});
	});
	if (watchdogSec > 0) {
		let sweeping = false;
		const runSweep = () => {
			if (sweeping) return;
			sweeping = true;
			let out = "";
			try {
				const child = spawn(process.execPath, [resolve(process.argv[1]), "watchdog", "--all-bots"], {
					env: { ...process.env, OMP_BOT_STATE: STATE },
					stdio: ["ignore", "pipe", "ignore"],
				});
				const timer = setTimeout(() => child.kill("SIGKILL"), 30000);
				child.stdout?.on("data", chunk => {
					out += chunk.toString("utf8");
				});
				child.on("error", () => {});
				child.once("close", () => {
					clearTimeout(timer);
					sweeping = false;
					out = out.trim();
					if (out && out !== "no helpers reaped") console.log(out);
				});
			} catch {
				sweeping = false;
			}
		};
		runSweep();
		setInterval(runSweep, watchdogSec * 1000);
	}
	await new Promise(() => {});
} else fail(usage);
