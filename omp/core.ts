import { closeSync, existsSync, openSync, readSync, realpathSync, rmSync, statSync, writeFileSync } from "node:fs";
import { basename, dirname, join } from "node:path";
import { ROOT, STATE } from "./paths";

const LOOP_ABORTS = 6;
const LOOP_TAIL = 32768;
const VIEWER_SURFACE = '\x1b_tsp;o;{"id":"omp-bot-viewer","mode":"flow","listen":false,"closable":true}\x1b\\';

export function genFingerprint(name = process.env.OMP_BOT_NAME ?? "") {
	const raw = process.env.OMP_BOT_GEN_PATHS;
	const paths =
		raw !== undefined
			? raw.split(":").filter(Boolean)
			: [
					"/run/luin/booted",
					join(ROOT, "bin", "omp-bot"),
					"/etc/luinos/omp-bot/bot-no-advisor.yml",
					join(STATE, "bots", name, "config.yml"),
				];
	return paths
		.map(path => {
			try {
				const real = realpathSync(path);
				return `${path}\t${real}\t${statSync(real, { bigint: true }).mtimeNs}`;
			} catch {
				return `${path}\tmissing`;
			}
		})
		.join("\n");
}

export function abortedRun(file: string): number {
	let text: string;
	try {
		const size = statSync(file).size;
		const length = Math.min(size, LOOP_TAIL);
		const buffer = Buffer.allocUnsafe(length);
		const fd = openSync(file, "r");
		try {
			readSync(fd, buffer, 0, length, size - length);
		} finally {
			closeSync(fd);
		}
		text = buffer.toString("utf8");
	} catch {
		return 0;
	}
	let run = 0;
	for (const line of text.split("\n").reverse()) {
		if (!line) continue;
		let entry;
		try {
			entry = JSON.parse(line);
		} catch {
			return run;
		}
		if (entry?.type === "custom" && entry.customType === "session_activation") return run;
		if (entry?.type !== "message") continue;
		const message = entry.message;
		if (message?.role !== "assistant") continue;
		if (message.stopReason !== "aborted") return run;
		if (Array.isArray(message.content) && message.content.length > 0) return run;
		run += 1;
		if (run >= LOOP_ABORTS) return run;
	}
	return run;
}

export default function core(pi) {
	const name = process.env.OMP_BOT_NAME;
	if (!name) {
		const dir = process.argv[process.argv.indexOf("--session-dir") + 1] ?? "";
		if (process.env.TERN_PANE && basename(dir) === "sessions" && dirname(dirname(dir)) === join(STATE, "bots")) pi.on("session_start", () => process.exit(76));
		return;
	}
	const restart = join(STATE, "bots", name, "restart");
	const saved = join(STATE, "bots", name, "model");

	pi.setLabel("Bot core");

	pi.on("session_start", async (_event, c) => {
		if (c.agent?.kind === "sub") return;
		const relaunch = (why?: string) => {
			if (why) c.ui?.notify?.(why, "warning");
			if (process.env.OMP_BOT_RELAUNCH) { try { writeFileSync(process.env.OMP_BOT_RELAUNCH, ""); } catch {} }
			c.shutdown();
		};
		const genAtStart = genFingerprint(name);
		let genRestarting = false;
		const changes = () => ((c as any).sessionManager?.getBranch?.() ?? []).filter(entry => entry.type === "model_change");
		const bare = (model: string) => model.replace(/@[^/@]*$/, "");
		let seen = changes().at(-1)?.id;
		let current = c.model ? `${c.model.provider}/${c.model.id}` : "";
		const keepPick = () => {
			const all = changes();
			for (const { role, model } of all.slice(all.findIndex(entry => entry.id === seen) + 1)) {
				if (role === "temporary" || (role !== "fallback" && role !== "prewalk" && bare(model) !== current)) writeFileSync(saved, `${model}\n`);
				current = bare(model);
			}
			seen = all.at(-1)?.id;
		};
		c.setInterval(() => {
			keepPick();
			const file = (c as any).sessionManager?.getSessionFile?.();
			if (file && abortedRun(file) >= LOOP_ABORTS) {
				relaunch(`omp-bot: ${LOOP_ABORTS} aborted turns in a row, restarting`);
				return;
			}
			if (existsSync(restart)) {
				if (!c.isIdle() || c.hasPendingMessages?.()) return;
				if ((c.getAsyncJobSnapshot?.()?.running.length ?? 0) > 0) return;
				rmSync(restart, { force: true });
				relaunch();
				return;
			}
			if (genRestarting) return;
			if (!c.isIdle() || c.hasPendingMessages?.()) return;
			if ((c.getAsyncJobSnapshot?.()?.running.length ?? 0) > 0) return;
			if (genFingerprint(name) === genAtStart) return;
			genRestarting = true;
			relaunch("omp-bot: runtime generation changed, restarting");
		}, 1000);
		if (process.env.OMP_BOT_SERVED) {
			c.setTimeout(() => {
				try {
					writeFileSync("/dev/tty", VIEWER_SURFACE);
				} catch {}
			}, 3000);
		}
		if (pi.getSessionName?.() !== name) await pi.setSessionName?.(name);
	});
}
