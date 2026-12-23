import { randomBytes } from "node:crypto";
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { unsetLocale } from "./locale.ts";
import { STATE } from "./paths.ts";
import { announceDone, installQuietDone } from "./quiet.ts";

const DIR = join(STATE, "bots", process.env.OMP_BOT_NAME ?? "-", "checks");
const ROUNDS = Number(process.env.OMP_BOT_CHECK_ROUNDS) || 3;
const TIMEOUT = 600000;
const POLL_MS = 2000;
const TAIL = 1200;
const EXPIRES = 12 * 60 * 60 * 1000;
const SETTLE = 30000;

function readJson(path) {
	try {
		return JSON.parse(readFileSync(path, "utf8"));
	} catch {
		return undefined;
	}
}

function cleanId(id) {
	return String(id ?? "")
		.trim()
		.replace(/[^A-Za-z0-9._-]+/g, "_")
		.replace(/^\.+/, "")
		.slice(0, 80);
}

export default function (pi) {
	const name = process.env.OMP_BOT_NAME;
	if (!name) return;
	pi.setLabel("Bot done-checks");
	installQuietDone(pi);
	const specs = new Map();
	const watched = new Map();
	let timer;
	let where;

	const take = id => {
		const key = cleanId(id);
		if (!key) return undefined;
		const file = join(DIR, `${key}.json`);
		const live = join(DIR, `${key}.live`);
		if (existsSync(file)) renameSync(file, live);
		return readJson(live);
	};

	const lastWords = id => {
		const key = cleanId(id);
		if (!key) return "";
		try {
			const file = where?.sessionManager?.getSessionFile?.();
			if (!file) return "";
			let text = "";
			for (const line of readFileSync(file.replace(/\.jsonl$/, `/${key}.jsonl`), "utf8").split("\n")) {
				if (!line.includes('"assistant"')) continue;
				const message = JSON.parse(line)?.message;
				if (message?.role !== "assistant") continue;
				const said = (message.content ?? [])
					.filter(part => part?.type === "text")
					.map(part => part.text)
					.join("")
					.trim();
				if (said) text = said;
			}
			return text.length > TAIL ? `${text.slice(0, TAIL)}…` : text;
		} catch {
			return "";
		}
	};

	const forget = id => {
		const key = cleanId(id);
		if (!key) return;
		watched.delete(key);
		specs.delete(key);
		for (const kind of ["json", "live", "status"]) rmSync(join(DIR, `${key}.${kind}`), { force: true });
	};

	const fail = (id, text) => {
		const report = lastWords(id);
		pi.sendMessage(
			{ customType: "done-check", content: report ? `${text}\n\nHelper's last word: ${report}` : text, display: false },
			{ deliverAs: "followUp", triggerTurn: true },
		);
		forget(id);
	};

	const pass = (id, entry, rounds) => {
		announceDone(pi, {
			ask: entry.ask || id,
			agent: id,
			check: entry.command,
			note: rounds ? `after ${rounds} failed ${rounds === 1 ? "try" : "tries"}` : "",
			output: lastWords(id),
		}, where);
		forget(id);
	};

	const sweep = () => {
		for (const [id, entry] of watched) {
			const seen = readJson(join(DIR, `${id}.status`));
			if (seen?.state === "passed") {
				pass(id, entry, seen.rounds);
				continue;
			}
			if (seen?.state === "failed") {
				fail(
					id,
					`Done-check on ${id} failed every try (${seen.rounds}) and the helper stopped: \`${entry.command}\` exited ${seen.code}. ${seen.output || "(no output)"}`,
				);
				continue;
			}
			const age = Date.now() - entry.since;
			if (entry.resumed && age > SETTLE && !where?.getAsyncJobSnapshot?.()?.running.some(job => cleanId(job.id) === id)) {
				fail(id, `The bot restarted before the done-check on ${id} finished, so it did not run to the end. Treat the result as unchecked and run it yourself: \`${entry.command}\``);
				continue;
			}
			if (age > EXPIRES) forget(id);
		}
		if (watched.size === 0 && timer !== undefined) {
			where?.clearTimer?.(timer);
			timer = undefined;
		}
	};

	const watch = (ctx, id, command, ask, resumed = false) => {
		if (!id) return;
		watched.set(id, { command, ask, resumed, since: Date.now() });
		where = ctx;
		if (timer === undefined) {
			timer = ctx.setInterval(sweep, POLL_MS);
			timer?.unref?.();
		}
	};

	pi.on("agent_end", async (event, ctx) => {
		if (ctx.agent?.kind !== "sub" || event.willContinue || ctx.hasPendingMessages()) return;
		const id = cleanId(ctx.agent.id);
		if (!id) return;
		let mine = specs.get(id);
		if (!mine) {
			mine = take(id);
			if (mine) specs.set(id, mine);
		}
		if (!mine?.command) return;
		const reason = event.messages?.findLast(message => message.role === "assistant")?.stopReason;
		if (reason === "aborted" || reason === "error" || reason === "length") return;
		const file = join(DIR, `${id}.status`);
		const before = readJson(file) ?? { rounds: 0 };
		if (before.state === "passed" || before.state === "failed") return;
		if ((before.rounds ?? 0) > mine.rounds) return;
		const result = await pi.exec("env", [...unsetLocale(), "sh", "-c", mine.command], { cwd: mine.cwd, timeout: TIMEOUT });
		const output = `${result.stdout ?? ""}\n${result.stderr ?? ""}`.trim();
		const tail = output.length > TAIL ? `…${output.slice(-TAIL)}` : output;
		if (result.code !== 0) {
			const rounds = (before.rounds ?? 0) + 1;
			writeFileSync(
				file,
				JSON.stringify({
					state: rounds > mine.rounds ? "failed" : "running",
					rounds,
					code: result.code,
					output: tail,
				}),
			);
			if (rounds > mine.rounds) return;
			pi.sendMessage(
				{
					customType: "done-check",
					content: `Not done: the done-check exited ${result.code} (round ${rounds} of ${mine.rounds}).\n${tail || "(no output)"}\n\nKeep working until it passes.`,
					display: false,
				},
				{ deliverAs: "followUp", triggerTurn: true },
			);
			return;
		}
		writeFileSync(file, JSON.stringify({ state: "passed", rounds: before.rounds ?? 0 }));
	});

	pi.on("session_start", async (_event, ctx) => {
		if (ctx.agent?.kind === "sub") {
			const id = cleanId(ctx.agent.id);
			if (id) {
				const spec = take(id);
				if (spec) specs.set(id, spec);
			}
			return;
		}
		for (const file of existsSync(DIR) ? readdirSync(DIR) : []) {
			const spec = file.endsWith(".live") && readJson(join(DIR, file));
			if (spec) watch(ctx, file.slice(0, -5), spec.command, spec.ask, true);
		}
		let native;
		try {
			native = pi.getAllTools().find(tool => tool.name === "task" && tool.sourceInfo?.source === "builtin");
		} catch {}
		const schema = native?.parameters?.toJsonSchema?.({ target: "draft-2020-12" });
		const item = schema?.properties?.tasks?.items?.properties;
		if (!item) return;
		item.check = {
			type: "string",
			description: "Hidden post-stop shell check; non-zero output continues helper.",
		};
		pi.registerTool({
			name: "task",
			label: "Task",
			description: `${native.description ?? "Spawn subagents."}\n\`check\`: hidden post-stop shell check (up to ${ROUNDS} rounds).`,
			parameters: schema,
			loadMode: "essential",
			async execute(toolCallId, params, signal, onUpdate, ctx) {
				const tasks = Array.isArray(params?.tasks) ? params.tasks : undefined;
				if (!tasks) return await ctx.invokeTool(params, { signal, onUpdate });
				const checks = [];
				const clean = tasks.map((task, index) => {
					const { check: rawCommand, ...rest } = task ?? {};
					const command = typeof rawCommand === "string" && rawCommand.trim().length > 0 ? rawCommand.trim() : "";
					if (!command) return rest;
					const id = cleanId(rest.name) || `Checked${randomBytes(4).toString("hex")}${index}`;
					const ask = typeof rest.task === "string" && rest.task.trim() ? rest.task.trim() : id;
					checks[index] = { id, command, ask };
					mkdirSync(DIR, { recursive: true });
					writeFileSync(
						join(DIR, `${id}.json`),
						JSON.stringify({ command, ask, cwd: ctx.cwd, rounds: ROUNDS }),
					);
					return { ...rest, name: id };
				});
				const result = await ctx.invokeTool({ ...params, tasks: clean }, { signal, onUpdate });
				const spawns = result?.details?.progress ?? result?.details?.results ?? [];
				for (const spawn of spawns) {
					const want = checks[spawn?.index];
					if (!want) continue;
					const kept = join(DIR, `${want.id}.json`);
					const spawnId = cleanId(spawn.id);
					if (spawnId && spawnId !== want.id && existsSync(kept)) {
						writeFileSync(join(DIR, `${spawnId}.json`), JSON.stringify(readJson(kept)));
						rmSync(kept, { force: true });
						want.id = spawnId;
					}
					watch(ctx, want.id, want.command, want.ask);
				}
				sweep();
				return result;
			},
		});
	});
}