import { plugin } from "bun";
import { existsSync, mkdirSync, writeFileSync } from "node:fs";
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
	const out = { sent: [], handlers: {}, warned: [] };
	out.on = (event, handler) => (out.handlers[event] = handler);
	out.tools = {};
	out.registerTool = tool => (out.tools[tool.name] = tool);
	out.registerMessageRenderer = () => {};
	out.setLabel = () => {};
	out.sendMessage = message => out.sent.push(message);
	out.logger = { warn: (...args) => out.warned.push(args) };
	return out;
}

function context(kind, extra = {}) {
	const ctx = { agent: { kind }, isIdle: () => true, hasPendingMessages: () => false, timers: [], ...extra };
	ctx.setTimeout = fn => (ctx.timers.push(fn), {});
	ctx.setInterval = fn => (ctx.timers.push(fn), {});
	return ctx;
}

const settle = () => Bun.sleep(400);
const ended = (stopReason, more = {}) => ({ messages: [{ role: "assistant", stopReason }], ...more });

async function delivered() {
	const { default: board } = await import(join(ROOT, "omp/board.ts"));
	const main = api();
	const child = api();
	board(main);
	const mainCtx = context("main");
	main.handlers.session_start({}, mainCtx);
	board(child);
	child.handlers.session_start({}, context("sub"));
	mainCtx.timers[0]();
	await settle();
	return { main, child, mainCtx, tick: mainCtx.timers[1] };
}

const scenarios = {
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
	async unstarted() {
		const { main, tick } = await delivered();
		for (let round = 0; round < 3; round++) {
			now += 31000;
			tick();
			await settle();
		}
		return { main: main.sent.length, warned: main.warned.length };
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
};

console.log(JSON.stringify(await scenarios[process.argv[2]]()));
process.exit(0);
