import { plugin } from "bun";
import { existsSync, mkdirSync, readFileSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { join } from "node:path";

plugin({
	setup(build) {
		build.module("@oh-my-pi/pi-tui", () => ({ exports: { jsx: () => null, signal: value => ({ value }) }, loader: "object" }));
	},
});

const ROOT = join(import.meta.dir, "..");
let now = Date.now();
Date.now = () => now;

function api() {
	const out = { sent: [], sendOpts: [], user: [], handlers: {}, warned: [] };
	out.on = (event, handler) => (out.handlers[event] = handler);
	out.commands = {};
	out.registerCommand = (name, options) => (out.commands[name] = options);
	out.entries = [];
	out.appendEntry = (customType, data) => out.entries.push({ customType, data });
	out.tools = {};
	out.registerTool = tool => (out.tools[tool.name] = tool);
	out.registerMessageRenderer = () => {};
	out.setLabel = () => {};
	out.sendMessage = (message, opts) => { out.sent.push(message); out.sendOpts.push(opts); };
	out.sendUserMessage = async message => out.user.push(message);
	out.logger = { warn: (...args) => out.warned.push(args) };
	return out;
}

function context(kind, extra = {}) {
	const ctx = { agent: { kind }, isIdle: () => true, hasPendingMessages: () => false, timers: [], ...extra };
	ctx.ui = { setStatus: (_, text) => (ctx.status = text), notify: () => {} };
	ctx.abort = () => (ctx.aborted = true);
	ctx.setTimeout = fn => (ctx.timers.push(fn), {});
	ctx.setInterval = fn => (ctx.timers.push(fn), {});
	return ctx;
}

const settle = () => Bun.sleep(400);
const ended = (stopReason, more = {}) => ({ messages: [{ role: "assistant", stopReason }], ...more });

const blocked = { role: "assistant", stopReason: "error", errorMessage: "private provider detail (code=misalignment_policy_violation)" };

async function delivered(branch = []) {
	const { default: board } = await import(join(ROOT, "omp/board.ts"));
	const main = api();
	const child = api();
	board(main);
	const mainCtx = context("main", { sessionManager: { getBranch: () => branch } });
	main.handlers.session_start({}, mainCtx);
	board(child);
	child.handlers.session_start({}, context("sub"));
	mainCtx.timers[0]();
	await settle();
	return { main, child, mainCtx, tick: mainCtx.timers[1] };
}

async function busy() {
	const { default: board } = await import(join(ROOT, "omp/board.ts"));
	const main = api();
	board(main);
	const mainCtx = context("main", { isIdle: () => false, sessionManager: { getBranch: () => [] } });
	main.handlers.session_start({}, mainCtx);
	main.handlers.agent_start({}, mainCtx);
	mainCtx.timers[0]();
	await settle();
	const tick = async () => { mainCtx.timers[1](); await settle(); };
	const land = () => main.handlers.message_end({ message: { role: "custom", ...main.sent.at(-1) } }, mainCtx);
	const idle = () => { mainCtx.isIdle = () => true; };
	return { main, mainCtx, tick, land, idle };
}

const scenarios = {
	async midturn() {
		const { main, mainCtx, tick, land, idle } = await busy();
		const during = main.sent.length;
		await tick();
		land();
		await tick();
		const repeats = main.sent.length - during;
		idle();
		await main.handlers.agent_end(ended("stop"), mainCtx);
		now += 60000;
		await tick();
		return { during, how: main.sendOpts[0], body: main.sent[0]?.details?.mentions?.[0]?.body, repeats, after: main.sent.length };
	},
	async midturnFailed() {
		const { main, mainCtx, tick, land, idle } = await busy();
		land();
		idle();
		await main.handlers.agent_end(ended("error"), mainCtx);
		await tick();
		const early = main.sent.length;
		now += 31 * 60000;
		await tick();
		return { early, later: main.sent.length, how: main.sendOpts.at(-1) };
	},
	async midturnStranded() {
		const { main, mainCtx, tick, idle } = await busy();
		idle();
		await main.handlers.agent_end(ended("stop"), mainCtx);
		await tick();
		const early = main.sent.length;
		now += 31000;
		await tick();
		return { early, later: main.sent.length };
	},
	async route() {
		const { main, child } = await delivered();
		return { main: main.sent.length, child: child.sent.length };
	},
	async parked() {
		const { main, mainCtx } = await delivered();
		const stub = main.sent[0]?.content;
		main.handlers.before_agent_start({ prompt: stub }, mainCtx);
		await main.handlers.agent_end(ended("stop", { willContinue: true, awaitingAsyncWork: true }), mainCtx);
		return { main: main.sent.length };
	},
	async continuing() {
		const { main, mainCtx, tick } = await delivered();
		main.handlers.before_agent_start({ prompt: main.sent[0]?.content }, mainCtx);
		await main.handlers.agent_end(ended("stop", { willContinue: true }), mainCtx);
		return { main: main.sent.length };
	},
	async errored() {
		const { main, mainCtx, tick } = await delivered();
		main.handlers.before_agent_start({ prompt: main.sent[0]?.content }, mainCtx);
		await main.handlers.agent_end(ended("error", { willContinue: true }), mainCtx);
		tick();
		await settle();
		return { main: main.sent.length };
	},
	async fallback() {
		const { main, mainCtx, tick } = await delivered();
		main.handlers.before_agent_start({ prompt: main.sent[0]?.content }, mainCtx);
		await main.handlers.agent_end(ended("error", { willContinue: true }), mainCtx);
		tick();
		await settle();
		await main.handlers.agent_end(ended("stop"), mainCtx);
		await settle();
		return { main: main.sent.length };
	},
	async interrupted() {
		const { main, mainCtx } = await delivered();
		main.handlers.before_agent_start({ prompt: main.sent[0]?.content }, mainCtx);
		const busy = { ...mainCtx, hasPendingMessages: () => true };
		await main.handlers.agent_end(ended("aborted"), busy);
		main.handlers.before_agent_start({ prompt: "an unrelated user message" }, mainCtx);
		await main.handlers.agent_end(ended("stop"), mainCtx);
		await settle();
		return { main: main.sent.length };
	},
	async retried_reply() {
		const { main, mainCtx } = await delivered();
		main.handlers.before_agent_start({ prompt: main.sent[0]?.content }, mainCtx);
		await main.handlers.agent_end(ended("error", { willContinue: true }), mainCtx);
		const answer = await main.tools.board_post.execute("call", { topic: "t/ext", body: "the answer" }, undefined, undefined, mainCtx);
		await main.handlers.agent_end(ended("stop"), mainCtx);
		await settle();
		return { main: main.sent.length, posted: answer?.details?.ok === true };
	},
	async transient_recovery() {
		const { main, mainCtx, tick } = await delivered();
		const haltFile = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME, "board-halt.json");
		const errors = [
			{ role: "assistant", stopReason: "error", errorMessage: "429 Too Many Requests: rate limit exceeded" },
			{ role: "assistant", stopReason: "error", errorMessage: "429 RESOURCE_EXHAUSTED: quota exceeded" },
			{ role: "assistant", stopReason: "error", errorMessage: "503 Service Unavailable" },
			{ role: "assistant", stopReason: "error", errorMessage: "network error: ECONNRESET" },
			{ role: "assistant", stopReason: "error", errorMessage: "429 Too Many Requests" },
			{ role: "assistant", stopReason: "error", errorMessage: "502 Bad Gateway" },
			{ role: "assistant", stopReason: "error", errorMessage: "429 rate_limit_exceeded" },
		];
		const expectedBackoffs = [30000, 60000, 120000, 240000, 480000, 960000, 1800000];
		const blockedBeforeBackoff = [];
		const sentAfterBackoff = [];
		let haltedAny = false;
		for (let i = 0; i < errors.length; i++) {
			const before = main.sent.length;
			main.handlers.before_agent_start({ prompt: main.sent.at(-1)?.content }, mainCtx);
			await main.handlers.agent_end({ messages: [errors[i]] }, mainCtx);
			if (existsSync(haltFile)) haltedAny = true;
			now += expectedBackoffs[i] - 1000;
			await tick();
			blockedBeforeBackoff.push(main.sent.length === before);
			now += 1000;
			await tick();
			sentAfterBackoff.push(main.sent.length === before + 1);
		}
		main.handlers.before_agent_start({ prompt: main.sent.at(-1)?.content }, mainCtx);
		await main.handlers.agent_end(ended("stop"), mainCtx);
		await settle();
		await tick();
		return {
			halted: haltedAny || existsSync(haltFile),
			hasResumeCmd: Boolean(main.commands["board-resume"]),
			status: mainCtx.status ?? null,
			blockedBeforeBackoff,
			sentAfterBackoff,
			main: main.sent.length,
		};
	},
	async stale_halt_cleanup() {
		const botDir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		const haltFile = join(botDir, "board-halt.json");
		mkdirSync(botDir, { recursive: true });
		writeFileSync(haltFile, JSON.stringify({ id: "01ARZ3NDEKTSV4RRFFQ69G5FAV", cause: "errors", seqs: [], reported: true }));
		const { main, mainCtx, tick } = await delivered();
		const removedAtStart = !existsSync(haltFile);
		main.handlers.before_agent_start({ prompt: main.sent[0]?.content }, mainCtx);
		await main.handlers.agent_end(ended("stop"), mainCtx);
		await settle();
		writeFileSync(haltFile, "corrupt-stale-halt");
		await tick();
		const removedAtTick = !existsSync(haltFile);
		return { removedAtStart, removedAtTick, main: main.sent.length, hasResumeCmd: Boolean(main.commands["board-resume"]), status: mainCtx.status ?? null };
	},
	async context_overflow_no_halt() {
		const botDir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		const haltFile = join(botDir, "board-halt.json");
		const restartFile = join(botDir, "restart");
		const { main, mainCtx, tick } = await delivered();
		const overMsg = { role: "assistant", stopReason: "error", errorMessage: "Input exceeds the maximum allowed input length" };
		main.handlers.before_agent_start({ prompt: main.sent[0]?.content }, mainCtx);
		await main.handlers.agent_end({ messages: [overMsg] }, mainCtx);
		const haltedAfterOver = existsSync(haltFile);
		const restartScheduled = existsSync(restartFile);
		now += 15000;
		await tick();
		const beforeBackoff = main.sent.length;
		now += 16000;
		await tick();
		const afterBackoff = main.sent.length;
		main.handlers.before_agent_start({ prompt: main.sent.at(-1)?.content }, mainCtx);
		await main.handlers.agent_end(ended("stop"), mainCtx);
		await settle();
		return { haltedAfterOver, restartScheduled, beforeBackoff, afterBackoff, aborted: Boolean(mainCtx.aborted), status: mainCtx.status ?? null };
	},
	async wake_transient_recovery() {
		const { default: wake } = await import(join(ROOT, "omp/wake.ts"));
		const botDir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		const dir = join(botDir, "wake");
		const held = join(botDir, "wake.json");
		const haltFile = join(botDir, "board-halt.json");
		mkdirSync(dir, { recursive: true });
		writeFileSync(join(dir, "01-note.json"), JSON.stringify({ id: "n1", text: "retry me", hop: 1 }));
		const note = api();
		const ctx = context("main");
		wake(note);
		await note.handlers.session_start({}, ctx);
		ctx.timers[0]();
		ctx.timers[1]();
		await settle();
		const delays = [30000, 60000, 120000, 240000];
		const sentCounts = [note.sent.length];
		for (const delay of delays) {
			await note.handlers.agent_end(ended("error"), ctx);
			now += delay - 1000;
			ctx.timers[1]();
			now += 1000;
			ctx.timers[1]();
			await settle();
			sentCounts.push(note.sent.length);
		}
		await note.handlers.agent_end(ended("stop"), ctx);
		ctx.timers[1]();
		await settle();
		return { sentCounts, heldAfterRecovery: existsSync(held), halted: existsSync(haltFile) };
	},
	async superviseRecovery() {
		const { default: supervise } = await import(join(ROOT, "omp/supervise.ts"));
		const botDir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		const helpersDir = join(botDir, "helpers");
		const sessDir = join(botDir, "sessions");
		mkdirSync(helpersDir, { recursive: true });
		mkdirSync(sessDir, { recursive: true });
		const parent = join(sessDir, "p.jsonl");
		const staleSub = join(sessDir, "stale.jsonl");
		const freshSub = join(sessDir, "fresh.jsonl");
		const t0 = now - 60000;
		const tAnswered = now - 30000;
		const tAfter = now - 5000;
		writeFileSync(parent, `${JSON.stringify({ type: "message", timestamp: new Date(tAnswered).toISOString(), message: { role: "assistant", stopReason: "stop", content: [{ type: "text", text: "done" }], timestamp: tAnswered } })}\n`);
		writeFileSync(staleSub, `${JSON.stringify({ type: "message", timestamp: new Date(t0).toISOString(), message: { role: "assistant", stopReason: "stop", content: [{ type: "text", text: "old output" }], timestamp: t0 } })}\n`);
		writeFileSync(freshSub, `${JSON.stringify({ type: "message", timestamp: new Date(tAfter).toISOString(), message: { role: "assistant", stopReason: "stop", content: [{ type: "text", text: "fresh output" }], timestamp: tAfter } })}\n`);
		const staleMarker = join(helpersDir, "p.Stale.json");
		const freshMarker = join(helpersDir, "p.Fresh.json");
		writeFileSync(staleMarker, JSON.stringify({ id: "Stale", agent: "task", transcript: staleSub, parent, since: t0 }));
		writeFileSync(freshMarker, JSON.stringify({ id: "Fresh", agent: "task", transcript: freshSub, parent, since: tAfter }));

		(globalThis as { ompVerbatimProviders?: Set<string> }).ompVerbatimProviders = new Set(["agy"]);
		const agyApi = api();
		const agyCtx = context("main", { model: { provider: "agy", id: "gemini-4-neon" }, sessionManager: { getSessionFile: () => parent } });
		supervise(agyApi);
		await agyApi.handlers.session_start({}, agyCtx);
		agyCtx.timers[0]();
		const agyCount = agyApi.sent.length;
		const agyTrigger = agyApi.sendOpts[0]?.triggerTurn;
		const agyHasStale = String(agyApi.sent[0]?.content ?? "").includes("Stale");
		const agyHasFresh = String(agyApi.sent[0]?.content ?? "").includes("Fresh");
		const staleGone = !existsSync(staleMarker);
		const freshGoneAfterAgy = !existsSync(freshMarker);

		writeFileSync(freshMarker, JSON.stringify({ id: "Fresh", agent: "task", transcript: freshSub, parent, since: tAfter }));
		const codexApi = api();
		const codexCtx = context("main", { model: { provider: "openai-codex", id: "gpt-6.2-sol" }, sessionManager: { getSessionFile: () => parent } });
		supervise(codexApi);
		await codexApi.handlers.session_start({}, codexCtx);
		codexCtx.timers[0]();
		const codexTrigger = codexApi.sendOpts[0]?.triggerTurn;
		const freshKeptAfterCodex = existsSync(freshMarker);

		return { agyCount, agyTrigger, agyHasStale, agyHasFresh, staleGone, freshGoneAfterAgy, codexTrigger, freshKeptAfterCodex };
	},
	async superviseTerminal() {
		const { default: supervise } = await import(join(ROOT, "omp/supervise.ts"));
		const botDir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		const helpersDir = join(botDir, "helpers");
		const sessDir = join(botDir, "sessions");
		mkdirSync(helpersDir, { recursive: true });
		mkdirSync(sessDir, { recursive: true });
		const parent = join(sessDir, "p.jsonl");
		const earlier = now - 120000;
		writeFileSync(parent, `${JSON.stringify({ type: "message", timestamp: new Date(earlier).toISOString(), message: { role: "assistant", stopReason: "stop", content: [{ type: "text", text: "earlier" }], timestamp: earlier } })}\n`);
		const negSub = join(sessDir, "neg.jsonl");
		const posSub = join(sessDir, "pos.jsonl");
		writeFileSync(negSub, `${JSON.stringify({ type: "message", timestamp: new Date(now).toISOString(), message: { role: "assistant", stopReason: "tool_calls", content: [{ type: "text", text: "partial" }], timestamp: now } })}\n`);
		writeFileSync(posSub, `${JSON.stringify({ type: "message", timestamp: new Date(now).toISOString(), message: { role: "assistant", stopReason: "stop", content: [{ type: "text", text: "final" }], timestamp: now } })}\n`);
		const negMarker = join(helpersDir, "p.Neg.json");
		const posMarker = join(helpersDir, "p.Pos.json");
		writeFileSync(negMarker, JSON.stringify({ id: "Neg", agent: "task", transcript: negSub, parent, since: now }));
		const negApi = api();
		const negCtx = context("main", { sessionManager: { getSessionFile: () => parent } });
		supervise(negApi);
		await negApi.handlers.session_start({}, negCtx);
		negCtx.timers[0]();
		const negCount = negApi.sent.length;
		writeFileSync(posMarker, JSON.stringify({ id: "Pos", agent: "task", transcript: posSub, parent, since: now }));
		const posApi = api();
		const posCtx = context("main", { sessionManager: { getSessionFile: () => parent } });
		supervise(posApi);
		await posApi.handlers.session_start({}, posCtx);
		posCtx.timers[0]();
		const posCount = posApi.sent.length;
		const posText = String(posApi.sent[0]?.content ?? "");
		return {
			negCount,
			negMarkerKept: existsSync(negMarker),
			posCount,
			posSentNeg: posText.includes("Neg"),
			posCompleted: posText.includes('status="completed"') && posText.includes('id="Pos"'),
		};
	},
	async wakeCoalesce() {
		const { default: wake } = await import(join(ROOT, "omp/wake.ts"));
		const dir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME, "wake");
		mkdirSync(dir, { recursive: true });
		writeFileSync(join(dir, "01-a.json"), JSON.stringify({ id: "a", text: "job one", hop: 1 }));
		writeFileSync(join(dir, "02-u.json"), JSON.stringify({ id: "u", text: "direct user", hop: 1, user: true }));
		writeFileSync(join(dir, "03-b.json"), JSON.stringify({ id: "b", text: "job two", hop: 2 }));
		writeFileSync(join(dir, "04-c.json"), JSON.stringify({ id: "c", text: "job three", hop: 1 }));
		const note = api();
		const ctx = context("main");
		wake(note);
		await note.handlers.session_start({}, ctx);
		ctx.timers[0]();
		ctx.timers[1]();
		await settle();
		const firstSelf = note.sent.length;
		const firstUser = note.user.length;
		const firstText = String(note.sent[0]?.details?.text ?? "");
		const firstCount = Number(note.sent[0]?.details?.count ?? 0);
		await note.handlers.agent_end(ended("stop"), ctx);
		ctx.timers[1]();
		await settle();
		return { firstSelf, firstUser, firstCount, hasAll: firstText.includes("job one") && firstText.includes("job two") && firstText.includes("job three"), finalSelf: note.sent.length, finalUser: note.user.length, userText: note.user[0] ?? "" };
	},
	async wakeErrorPreserved() {
		const { default: wake } = await import(join(ROOT, "omp/wake.ts"));
		const botDir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		const dir = join(botDir, "wake");
		const held = join(botDir, "wake.json");
		mkdirSync(dir, { recursive: true });
		writeFileSync(join(dir, "01-err.json"), JSON.stringify({ id: "e1", text: "swarm done", hop: 1, user: true }));
		const note = api();
		const ctx = context("main");
		wake(note);
		await note.handlers.session_start({}, ctx);
		ctx.timers[0]();
		ctx.timers[1]();
		await settle();
		await note.handlers.agent_end(ended("error"), ctx);
		ctx.timers[1]();
		await settle();
		const heldAfterErr = existsSync(held);
		const sentBeforeBackoff = note.user.length;
		now += 31000;
		ctx.timers[1]();
		await settle();
		const sentAfterBackoff = note.user.length;
		await note.handlers.agent_end(ended("stop"), ctx);
		ctx.timers[1]();
		await settle();
		return { heldAfterErr, sentBeforeBackoff, sentAfterBackoff, heldAfterOk: existsSync(held) };
	},
	async wakeUsedUp() {
		const { default: wake } = await import(join(ROOT, "omp/wake.ts"));
		const botDir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		const held = join(botDir, "wake.json");
		const run = async (errorMessage) => {
			rmSync(held, { force: true });
			mkdirSync(join(botDir, "wake"), { recursive: true });
			writeFileSync(join(botDir, "wake", "01.json"), JSON.stringify({ id: "w1", text: "a helper finished", hop: 1, user: true }));
			const note = api();
			const ctx = context("main");
			wake(note);
			await note.handlers.session_start({}, ctx);
			ctx.timers[0]();
			for (let at = 0; at < 12; at++) {
				ctx.timers[1]();
				await settle();
				await note.handlers.agent_end({ messages: [{ role: "assistant", stopReason: "error", errorMessage }] }, ctx);
				now += 31 * 60000;
			}
			return { kept: existsSync(held), sent: note.user.length };
		};
		return { usedUp: await run("Every account for a/b is used up. The first resets Tue. Pick another model with /model."), other: await run("boom") };
	},
	async wakeResumedTurn() {
		const { default: wake } = await import(join(ROOT, "omp/wake.ts"));
		const botDir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		const held = join(botDir, "wake.json");
		mkdirSync(join(botDir, "wake"), { recursive: true });
		const queued = now - 60000;
		const note = { type: "message", message: { role: "user", timestamp: queued + 1000, content: [{ type: "text", text: "helper done" }] } };
		const other = { type: "message", message: { role: "user", timestamp: queued + 2000, content: "something else" } };
		const reply = (stopReason, content = []) => ({ type: "message", message: { role: "assistant", stopReason, content } });
		const self = { type: "custom_message", customType: "self-note", details: { id: `${queued}-abcd` } };
		const run = async (branch, user = true) => {
			writeFileSync(held, JSON.stringify({ id: `${queued}-abcd`, text: "helper done", hop: 1, user }));
			const bot = api();
			const ctx = context("main", { sessionManager: { getBranch: () => branch } });
			wake(bot);
			await bot.handlers.session_start({}, ctx);
			ctx.timers[0]();
			ctx.timers[1]();
			await settle();
			return { sent: bot.user.length + bot.sent.length, held: existsSync(held) };
		};
		const old = { type: "message", message: { ...note.message, timestamp: queued - 5000 } };
		return {
			resumed: await run([note, reply("aborted"), reply("toolUse"), reply("stop")]),
			steered: await run([note, reply("toolUse"), other, reply("stop")]),
			selfNote: await run([self, reply("aborted"), reply("stop")], false),
			unfinished: await run([note, reply("aborted")]),
			midTurn: await run([note, reply("stop", [{ type: "toolCall" }])]),
			failedThenOther: await run([note, reply("error"), other, reply("stop")]),
			olderSameText: await run([old, reply("stop")]),
			neverSent: await run([]),
		};
	},
	async wakeMidTurn() {
		const { default: wake } = await import(join(ROOT, "omp/wake.ts"));
		const botDir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		const held = join(botDir, "wake.json");
		mkdirSync(join(botDir, "wake"), { recursive: true });
		const run = async (lands, stop, user = false) => {
			rmSync(held, { force: true });
			writeFileSync(join(botDir, "wake", "a.json"), JSON.stringify({ id: "a", text: "helper done", hop: 1, user }));
			const bot = api();
			const branch = [];
			const ctx = context("main", { isIdle: () => false, sessionManager: { getBranch: () => branch } });
			wake(bot);
			await bot.handlers.session_start({}, ctx);
			ctx.timers[0]();
			const tick = ctx.timers[1];
			tick(); tick();
			const during = bot.sent.length;
			const how = bot.sendOpts[0]?.deliverAs;
			if (lands) {
				branch.push({ type: "custom_message", ...bot.sent[0] });
				bot.handlers.message_end({ message: { role: "custom", ...bot.sent[0] } }, ctx);
			}
			ctx.isIdle = () => true;
			await bot.handlers.agent_end(ended(stop), ctx);
			const heldAfter = existsSync(held);
			tick();
			now += 31 * 60000;
			tick();
			await settle();
			return { during, how, heldAfter, sent: bot.sent.length, user: bot.user.length };
		};
		return { landed: await run(true, "stop"), failed: await run(true, "error"), missed: await run(false, "stop"), brief: await run(false, "stop", true) };
	},
	async wakeDelivery() {
		const { default: wake } = await import(join(ROOT, "omp/wake.ts"));
		const dir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME, "wake");
		mkdirSync(dir, { recursive: true });
		writeFileSync(join(dir, "a-note.json"), JSON.stringify({ id: "a-note", text: "agent note", hop: 1 }));
		writeFileSync(join(dir, "b-brief.json"), JSON.stringify({ id: "b-brief", text: "scheduled briefing", hop: 1, user: true }));
		const note = api();
		note.state = process.env.OMP_BOT_STATE;
		const ctx = context("main");
		wake(note);
		await note.handlers.session_start({}, ctx);
		ctx.timers[0]();
		ctx.timers[1]();
		await settle();
		const selfSent = note.sent.length;
		const userSent = note.user.length;
		await note.handlers.agent_end(ended("stop"), ctx);
		ctx.timers[1]();
		await settle();
		ctx.timers[1]();
		await settle();
		return { self: selfSent, user: userSent, sent: note.sent.length, users: note.user.length, held: existsSync(join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME, "wake.json")) };
	},
	async recovered() {
		const { main } = await delivered([{ type: "message", message: blocked }, { type: "message", message: ended("stop").messages[0] }]);
		return { main: main.sent.length };
	},
	async unstarted() {
		const haltFile = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME, "board-halt.json");
		const { main, tick } = await delivered();
		now += 31000;
		await tick();
		const afterFirst = main.sent.length;
		now += 31000;
		await tick();
		const afterSecond = main.sent.length;
		now += 31000;
		await tick();
		const duringThirdBackoff = main.sent.length;
		now += 30000;
		await tick();
		const afterThirdBackoff = main.sent.length;
		return { afterFirst, afterSecond, duringThirdBackoff, afterThirdBackoff, halted: existsSync(haltFile), warned: main.warned.length };
	},
	async jobs() {
		const { default: core } = await import(join(ROOT, "omp/core.ts"));
		const dir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		mkdirSync(dir, { recursive: true });
		const restart = join(dir, "restart");
		const pi = api();
		let running = [{ id: "task-1" }];
		let pending = false;
		let shutdowns = 0;
		core(pi);
		const ctx = context("main", { hasPendingMessages: () => pending, getAsyncJobSnapshot: () => ({ running, recent: [] }), shutdown: () => shutdowns++ });
		await pi.handlers.session_start({}, ctx);
		const poll = ctx.timers[0];
		writeFileSync(restart, "");
		poll();
		const busy = { shutdowns, kept: existsSync(restart) };
		running = [];
		pending = true;
		poll();
		const queued = { shutdowns, kept: existsSync(restart) };
		pending = false;
		poll();
		return { busy, queued, idle: { shutdowns, kept: existsSync(restart) } };
	},
	async agent_start_long_turn() {
		const { main, mainCtx, tick } = await delivered();
		main.handlers.agent_start({}, mainCtx);
		now += 34000;
		await tick();
		const answer = await main.tools.board_post.execute("call", { topic: "t/ext", body: "agy reply" }, undefined, undefined, mainCtx);
		await main.handlers.agent_end(
			{
				messages: [
					{ role: "assistant", stopReason: "stop", content: [{ type: "toolCall" }, { type: "text" }] },
					{ role: "toolResult", content: [{ type: "text", text: "ok" }] },
				],
			},
			mainCtx,
		);
		await tick();
		return { main: main.sent.length, posted: answer?.details?.ok === true };
	},
	async ack_inflight_race() {
		const { main, mainCtx, tick } = await delivered();
		main.handlers.agent_start({}, mainCtx);
		const ending = main.handlers.agent_end(ended("stop"), mainCtx);
		const raced = tick();
		await Promise.all([ending, raced]);
		await tick();
		return { main: main.sent.length };
	},
	async ack_retry_without_redelivery() {
		const { main, mainCtx, tick } = await delivered();
		main.handlers.agent_start({}, mainCtx);
		const sock = process.env.OMP_BOARD_SOCK;
		process.env.OMP_BOARD_SOCK += ".missing";
		await main.handlers.agent_end(ended("stop"), mainCtx);
		process.env.OMP_BOARD_SOCK = sock;
		now += 31000;
		await tick();
		await tick();
		return { main: main.sent.length, warned: main.warned.length };
	},
	async safeguard_handoff() {
		const safeguardError = {
			role: "assistant",
			stopReason: "error",
			errorId: 0x1200,
			errorMessage: "Antigravity safeguard: Google's agent answers the user's own new message only, not a turn in progress",
		};
		const { main, mainCtx, tick } = await delivered();
		for (let i = 0; i < 2; i++) {
			main.handlers.before_agent_start({ prompt: main.sent.at(-1)?.content }, mainCtx);
			await main.handlers.agent_end(ended("error"), mainCtx);
			now += 60000;
			await tick();
		}
		main.handlers.before_agent_start({ prompt: main.sent.at(-1)?.content }, mainCtx);
		await main.handlers.agent_end({ messages: [safeguardError], willContinue: true }, mainCtx);
		const abortedAfterHandoff = Boolean(mainCtx.aborted);
		const statusAfterHandoff = mainCtx.status ?? null;
		await main.handlers.agent_end(ended("stop"), mainCtx);
		await settle();
		return { aborted: abortedAfterHandoff, status: statusAfterHandoff, main: main.sent.length };
	},
	async safeguard_zero_error_id() {
		const sgZero = {
			role: "assistant",
			stopReason: "error",
			errorId: 0,
			errorMessage: "Antigravity safeguard: Google's agent answers the user's own new message only, not a turn in progress",
		};
		const { main, mainCtx } = await delivered();
		for (let i = 0; i < 4; i++) {
			await main.handlers.agent_end({ messages: [sgZero] }, mainCtx);
		}
		const haltFile = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME, "board-halt.json");
		return { halted: existsSync(haltFile), status: mainCtx.status ?? null };
	},

	async coreGen() {
		const { default: core } = await import(join(ROOT, "omp/core.ts"));
		const dir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		mkdirSync(dir, { recursive: true });
		const gen = process.env.OMP_BOT_GEN_PATHS;
		const mode = process.env.OMP_GEN_CASE;
		const relaunch = join(dir, "relaunch");
		process.env.OMP_BOT_RELAUNCH = relaunch;
		let shutdowns = 0;
		let idle = true;
		let pending = false;
		let running = mode === "task" ? [{ id: "task-1" }] : [];
		const pi = api();
		core(pi);
		const ctx = context("main", { isIdle: () => idle, hasPendingMessages: () => pending, getAsyncJobSnapshot: () => ({ running, recent: [] }), shutdown: () => shutdowns++ });
		writeFileSync(gen, "gen1\n");
		await pi.handlers.session_start({}, ctx);
		if (mode !== "unchanged") {
			writeFileSync(gen, "gen2\n");
			utimesSync(gen, new Date(1900000000000), new Date(1900000000000));
		}
		if (mode === "midturn") idle = false;
		if (mode === "pending") pending = true;
		if (mode === "halted") writeFileSync(join(dir, "board-halt.json"), "{}");
		ctx.timers[0]();
		if (mode === "task") {
			const during = shutdowns;
			running = [];
			ctx.timers[0]();
			return { during, after: shutdowns };
		}
		return { shutdowns, relaunched: existsSync(relaunch), idle, pending };
	},
	async corePick() {
		const { default: core } = await import(join(ROOT, "omp/core.ts"));
		const dir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		mkdirSync(dir, { recursive: true });
		const change = (id, model, role) => ({ type: "model_change", id, model, role });
		const entries = [change("0", "anthropic/claude-opus-5-6", "default")];
		const pi = api();
		core(pi);
		const ctx = context("main", { isIdle: () => false, model: { provider: "anthropic", id: "claude-opus-5-6" }, sessionManager: { getBranch: () => entries } });
		await pi.handlers.session_start({}, ctx);
		const steps = [];
		const step = (...added) => {
			entries.push(...added);
			ctx.timers[0]();
			const file = join(dir, "model");
			steps.push(existsSync(file) ? readFileSync(file, "utf8").trim() : null);
		};
		step(change("1", "anthropic/claude-opus-5-6", "default"));
		step(change("2", "openai-codex/gpt-6.2-sol", "fallback"), change("3", "openai-codex/gpt-6.2-sol", "default"));
		step(change("4", "anthropic/claude-opus-5-6", "temporary"));
		step(change("5", "vercel/x@parasail", "default"));
		return { steps };
	},
	async restored_safeguard() {
		const safeguardEntry = {
			type: "message",
			message: { role: "assistant", stopReason: "error", errorId: 0x1200, errorMessage: "Antigravity safeguard: local handoff" },
		};
		const failedEntry = { type: "message", message: { role: "assistant", stopReason: "error", errorId: 0x21000, errorMessage: "429" } };
		const { main, mainCtx } = await delivered([safeguardEntry, failedEntry, safeguardEntry, failedEntry]);
		return { main: main.sent.length, status: mainCtx.status ?? null };
	},
	async board_read_default_max_bytes() {
		const { main, mainCtx } = await delivered();
		const defRes = await main.tools.board_read.execute("r1", { topic: "t/cap" }, undefined, undefined, mainCtx);
		const bigRes = await main.tools.board_read.execute("r2", { topic: "t/cap", max_bytes: 32768 }, undefined, undefined, mainCtx);
		const defText = defRes.content[0]?.text ?? "";
		const bigText = bigRes.content[0]?.text ?? "";
		return {
			defaultTruncated: Boolean(defRes.details?.truncated),
			defaultPosts: Array.isArray(defRes.details?.posts) ? defRes.details.posts.length : 0,
			defaultBytes: Buffer.byteLength(defText, "utf8"),
			bigTruncated: Boolean(bigRes.details?.truncated),
			bigPosts: Array.isArray(bigRes.details?.posts) ? bigRes.details.posts.length : 0,
			bigBytes: Buffer.byteLength(bigText, "utf8"),
		};
	},
	async board_hints_code_mode() {
		const key = Symbol.for("omp.codemode.tool");
		const g = globalThis as Record<symbol, unknown>;
		g[key] = "bash";
		try {
			const { main, mainCtx } = await delivered();
			const text = (res) => res.content[0]?.text ?? "";
			const bash = text(await main.tools.board_claim.execute("c1", { unit: "t/ext:bash" }, undefined, undefined, mainCtx));
			const missing = text(await main.tools.board_post.execute("p1", { topic: "t/ext" }, undefined, undefined, mainCtx));
			delete g[key];
			const tool = text(await main.tools.board_claim.execute("c2", { unit: "t/ext:tool" }, undefined, undefined, mainCtx));
			return { stub: String(main.sent[0]?.content ?? ""), bash, missing, tool };
		} finally {
			delete g[key];
		}
	},
	async board_claim_default_ttl() {
		const { main, mainCtx } = await delivered();
		const c = await main.tools.board_claim.execute("c1", { unit: "t/ext:ttl" }, undefined, undefined, mainCtx);
		return { ok: Boolean(c.details?.ok), ttlMs: (Number(c.details?.lease_until) || 0) - now };
	},
	async wakeSafeguardPromotion() {
		const { default: wake } = await import(join(ROOT, "omp/wake.ts"));
		const botDir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		const dir = join(botDir, "wake");
		const held = join(botDir, "wake.json");
		mkdirSync(dir, { recursive: true });
		writeFileSync(held, JSON.stringify({ id: "legacy-1", text: "[monitor:win-wake-deploy] ready", hop: 0, user: false }));
		writeFileSync(join(dir, "02-next.json"), JSON.stringify({ id: "next-2", text: "follow-up wake", hop: 0, user: true }));
		const note = api();
		const ctx = context("main");
		wake(note);
		await note.handlers.session_start({}, ctx);
		ctx.timers[0]();
		ctx.timers[1]();
		await settle();
		const initialSelf = note.sent.length;
		const initialUser = note.user.length;
		const sgErr = {
			role: "assistant",
			stopReason: "error",
			errorId: 0x1200,
			errorMessage: "Antigravity safeguard: Google's agent answers the user's own new message only, not a turn in progress",
		};
		await note.handlers.agent_end({ messages: [sgErr], willContinue: false }, ctx);
		const promotedHeld = JSON.parse(readFileSync(held, "utf8"));
		now += 1000;
		ctx.timers[1]();
		await settle();
		const afterPromoteSelf = note.sent.length;
		const afterPromoteUser = note.user.length;
		await note.handlers.agent_end(ended("stop"), ctx);
		const heldAfterFirst = existsSync(held);
		now += 1000;
		ctx.timers[1]();
		await settle();
		await note.handlers.agent_end(ended("stop"), ctx);
		return {
			initialSelf,
			initialUser,
			promotedUserFlag: promotedHeld.user === true,
			afterPromoteSelf,
			afterPromoteUser,
			heldAfterFirst,
			users: note.user,
			heldAtEnd: existsSync(held),
		};
	},
	async wakeSafeguardBoundedDrop() {
		const { default: wake } = await import(join(ROOT, "omp/wake.ts"));
		const botDir = join(process.env.OMP_BOT_STATE, "bots", process.env.OMP_BOT_NAME);
		const dir = join(botDir, "wake");
		const held = join(botDir, "wake.json");
		mkdirSync(dir, { recursive: true });
		writeFileSync(join(dir, "01-poison.json"), JSON.stringify({ id: "poison-1", text: "poison wake", hop: 0, user: false }));
		writeFileSync(join(dir, "02-good.json"), JSON.stringify({ id: "good-2", text: "unblocked wake", hop: 0, user: true }));
		const note = api();
		const ctx = context("main");
		wake(note);
		await note.handlers.session_start({}, ctx);
		ctx.timers[0]();
		ctx.timers[1]();
		await settle();
		const sgErr = {
			role: "assistant",
			stopReason: "error",
			errorId: 0,
			errorMessage: "Antigravity safeguard: Google's agent answers the user's own new message only, not a turn in progress",
		};
		await note.handlers.agent_end({ messages: [sgErr], willContinue: false }, ctx);
		now += 1000;
		ctx.timers[1]();
		await settle();
		await note.handlers.agent_end({ messages: [sgErr], willContinue: false }, ctx);
		now += 61000;
		ctx.timers[1]();
		await settle();
		await note.handlers.agent_end({ messages: [sgErr], willContinue: false }, ctx);
		const heldAfterDrop = existsSync(held);
		const warned = note.warned.length;
		now += 1000;
		ctx.timers[1]();
		await settle();
		await note.handlers.agent_end(ended("stop"), ctx);
		return {
			selfCount: note.sent.length,
			users: note.user,
			heldAfterDrop,
			warned,
			heldAtEnd: existsSync(held),
		};
	},
};

console.log(JSON.stringify(await scenarios[process.argv[2]]()));
process.exit(0);
