import { mkdirSync, renameSync, rmSync, writeFileSync } from "node:fs";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import {
	createRoot,
	effect,
	isSettled,
	jsx,
	settle,
	signal,
	type UiNode,
} from "@oh-my-pi/pi-tui";
import { avatarOf, drawAvatar } from "./avatar.ts";
import { Mark } from "./marks.ts";

const HOOKS = Symbol.for("finix.omp.nativeSurfaceHooks");
const VOICE_MODE = Symbol.for("finix.omp-work-fold.voiceMode");
const NAP_MS = Number(process.env.OMP_BOT_NAP_MS) || 45000;
const IDLE = ["Ready when you are.", "What are we building?", "Standing by.", "Ask me anything."];
const THINKING = ["Thinking it through", "Mulling it over", "Putting it together"];
const WORKING = ["Getting it done", "Making progress", "Working on it", "Handling it", "Chipping away"];
const DOING: Record<string, string> = {
	bash: "Running a few commands",
	eval: "Running a few commands",
	ssh: "Running a few commands",
	read: "Reading the file",
	grep: "Digging around",
	glob: "Digging around",
	find: "Digging around",
	ast_grep: "Digging around",
	lsp: "Digging around",
	edit: "Jotting it down",
	write: "Jotting it down",
	ast_edit: "Jotting it down",
	web_search: "Digging around",
	web_fetch: "Doing some reading",
	fetch: "Doing some reading",
	browser: "Clicking through pages",
	message_helper: "Checking with another Bot",
	mail: "Checking with another Bot",
	wait: "Waiting on results",
	ask: "Needs your input",
};
const TOOL_MOOD: Record<string, string> = {
	ask: "blocked",
	web_search: "searching",
	edit: "writing",
	write: "writing",
	ast_edit: "writing",
	wait: "waiting",
	message_helper: "sending",
	mail: "sending",
};
const MARK_STATE: Record<string, string> = {
	thinking: "thinking",
	talking: "streaming",
	working: "working",
	searching: "searching",
	writing: "writing",
	waiting: "waiting",
	sending: "sending",
	blocked: "blocked",
	error: "thinking",
};
const SETTLE_MS = 8000;
const TIMERS = { setTimeout: (fn: () => void, ms: number) => setTimeout(fn, ms), clearTimer: (timer: unknown) => clearTimeout(timer as ReturnType<typeof setTimeout>) };
const MAX_STEP = 60;
const ASSISTANT_ROLES = new Set(["omp.assistant", "omp.assistant.rewound"]);

type NativeNodesTransform = (nodes: readonly UiNode[]) => readonly UiNode[];
interface NativeSurfaceHook {
	readonly key: string;
	readonly order?: number;
	readonly main?: NativeNodesTransform;
	readonly dock?: NativeNodesTransform;
}
interface NativeSurfaceHookRegistry {
	list: readonly NativeSurfaceHook[];
	readonly listeners: Set<() => void>;
	register(hook: NativeSurfaceHook): () => void;
}

function registry(): NativeSurfaceHookRegistry {
	const g = globalThis as Record<symbol, NativeSurfaceHookRegistry | undefined>;
	return (g[HOOKS] ??= {
		list: [],
		listeners: new Set(),
		register(hook: NativeSurfaceHook) {
			this.list = [...this.list.filter(h => h.key !== hook.key), hook].sort(
				(a, b) => (a.order ?? 0) - (b.order ?? 0),
			);
			for (const fn of this.listeners) fn();
			return () => {
				this.list = this.list.filter(h => h !== hook);
				for (const fn of this.listeners) fn();
			};
		},
	});
}

function pick<T>(list: readonly T[], seed: number): T {
	return list[Math.abs(seed) % list.length];
}

function cleanStep(value: unknown): string {
	if (typeof value !== "string") return "";
	const step = value.replace(/\s+/g, " ").trim();
	if (!step) return "";
	return step.length > MAX_STEP ? `${step.slice(0, MAX_STEP - 1).trimEnd()}…` : step;
}

function taskStep(args: Record<string, unknown> | undefined): string {
	if (!Array.isArray(args?.tasks)) return "";
	const names = args.tasks.map((t: Record<string, unknown>) => (typeof t?.name === "string" ? t.name.trim() : "")).filter(Boolean);
	if (names.length > 0) return names.join(", ");
	const first = args.tasks[0] as Record<string, unknown> | undefined;
	return typeof first?.task === "string" ? first.task : "";
}

function stepOf(event: { intent?: unknown; args?: unknown; toolName?: string }, captured?: string): string {
	const args = event.args && typeof event.args === "object" ? (event.args as Record<string, unknown>) : undefined;
	for (const value of [event.intent, captured, args?.i, args?.toolSummary, args?.title, event.toolName === "task" ? taskStep(args) : undefined]) {
		const step = cleanStep(value);
		if (step) return step;
	}
	return "";
}

class Bot {
	name: string;
	look: ReturnType<typeof avatarOf>;
	tint: string;
	mark: Mark | undefined;
	markGen: number;
	mood: string;
	line: string;
	hero: boolean;
	turnStart: number;
	submitted: number;
	active: boolean;
	stopped: boolean;
	running: Map<string, { mood: string; label: string }>;
	intents: Map<string, string>;
	tui: { requestRender?: () => void } | undefined;
	clock: { setTimeout: (fn: () => void, ms: number) => unknown; clearTimer: (timer: unknown) => void } | undefined;
	published: string | undefined;
	live: boolean;
	moodAt: number;
	awake: [string, string, number?];
	timers: Record<string, unknown>;
	tick = signal(0);

	constructor() {
		this.name = process.env.OMP_BOT_NAME || "Pip";
		this.look = avatarOf(this.name, process.env.OMP_BOT_TINT);
		this.tint = this.look.tint;
		this.mark = undefined;
		this.markGen = -1;
		this.mood = "idle";
		this.line = pick(IDLE, Date.now());
		this.hero = true;
		this.turnStart = 0;
		this.submitted = 0;
		this.active = false;
		this.stopped = false;
		this.running = new Map();
		this.intents = new Map();
		this.tui = undefined;
		this.clock = undefined;
		this.published = undefined;
		this.live = false;
		this.moodAt = 0;
		this.awake = ["idle", this.line];
		this.timers = {};
	}

	rename(name: string) {
		this.name = name;
	}

	set(mood: string, line?: string) {
		if (this.mood === mood && (line === undefined || this.line === line)) return;
		if (this.mood !== mood || mood === "error" || mood === "happy") this.moodAt = Date.now();
		this.mood = mood;
		if (line !== undefined) this.line = line;
		this.render();
	}

	render() {
		this.publish();
		this.tick.set(this.tick.peek() + 1);
		this.tui?.requestRender?.();
	}

	moodFile() {
		const state = process.env.OMP_BOT_STATE;
		const name = process.env.OMP_BOT_NAME;
		return state && name ? `${state}/bots/${name}` : undefined;
	}

	id() {
		return process.env.OMP_BOT_NAME || this.name;
	}

	markState() {
		if (this.active) return MARK_STATE[this.mood] ?? "working";
		if (Date.now() - this.moodAt >= SETTLE_MS) return "idle";
		return this.mood === "happy" ? "finished" : this.mood === "error" ? "failed" : "idle";
	}

	publish(poke = false) {
		if (!this.live) return;
		const dir = this.moodFile();
		if (!dir) return;
		try {
			const id = this.id();
			const look = avatarOf(id, this.tint);
			if (look.shape !== this.mark?.shape) {
				this.look = look;
				this.mark = new Mark(id, look.shape);
				this.markGen = -1;
			}
			this.mark.enter(this.markState());
			if (poke) this.mark.poke();
			if (this.mark.gen === this.markGen) return;
			const left = this.mark.expires();
			if (left !== null) this.after("mark", Math.max(1000, left), () => this.mark?.renew() && this.publish());
			mkdirSync(dir, { recursive: true });
			writeFileSync(`${dir}/mark.css.tmp`, this.mark.css());
			renameSync(`${dir}/mark.css.tmp`, `${dir}/mark.css`);
			writeFileSync(`${dir}/mood.tmp`, `${this.mark.state} ${this.mark.gen} ${this.mark.shape}\n`);
			renameSync(`${dir}/mood.tmp`, `${dir}/mood`);
			this.markGen = this.mark.gen;
			this.published = this.mark.state;
		} catch {}
	}

	unpublish() {
		const dir = this.moodFile();
		if (!this.live) return;
		this.live = false;
		if (!dir || this.published === undefined) return;
		this.published = undefined;
		try {
			rmSync(`${dir}/mood`, { force: true });
		} catch {}
	}

	after(key: string, ms: number, fn: () => void) {
		if (!this.clock) return;
		this.cancel(key);
		this.timers[key] = this.clock.setTimeout(fn, ms);
	}

	cancel(key: string) {
		if (this.timers[key] !== undefined) this.clock?.clearTimer(this.timers[key]);
		this.timers[key] = undefined;
	}

	stopTimers() {
		for (const key of Object.keys(this.timers)) this.cancel(key);
	}

	nap() {
		this.after("nap", NAP_MS, () => {
			if (this.active || this.mood === "sleep" || this.mood === "drowsy") return;
			this.awake = [this.mood === "happy" ? "idle" : this.mood, this.line, this.moodAt];
			this.set("drowsy");
			this.after("nap", 12000, () => {
				if (!this.active && this.mood === "drowsy") this.set("sleep", "Napping. Boop to wake.");
			});
		});
	}

	wake() {
		if (this.mood !== "sleep" && this.mood !== "drowsy") return;
		const [mood, line, at] = this.awake;
		this.mood = mood;
		this.line = line;
		this.moodAt = at ?? Date.now();
		this.render();
	}

	poke() {
		this.wake();
		this.publish(true);
		this.render();
		if (!this.active) this.nap();
	}

	type() {
		this.wake();
		if (!this.active) this.nap();
	}
}

function buildTopNode(bot: Bot, stop: () => void): UiNode {
	return createRoot(() =>
		jsx("row", {
			role: `omp.bot.top.${bot.tint}`,
			align: "center",
			gap: "sm",
			onAction: (act: string) => {
				if (act === "interrupt") stop();
			},
			children: () => {
				bot.tick();
				const items: UiNode[] = [
					drawAvatar("still", bot.id(), false) as UiNode,
					jsx("text", { role: "omp.bot.name", wrap: "none", children: bot.name }) as UiNode,
				];
				if (bot.active) {
					items.push(
						jsx("row", {
							role: "omp.bot.stop",
							gap: "xs",
							align: "center",
							title: "Stop  esc",
							actions: { click: "interrupt" },
							children: [
								jsx("text", { wrap: "none", children: "Stop" }),
								jsx("kbd", { keys: ["escape"] }),
							],
						}) as UiNode,
					);
				}
				return items;
			},
		}) as UiNode,
	);
}

function buildHeroNode(bot: Bot): UiNode {
	return createRoot(() =>
		jsx("col", {
			role: `omp.bot.hero.${bot.tint}`,
			align: "center",
			gap: "sm",
			children: () => {
				bot.tick();
				return [
					drawAvatar("hero", bot.id(), false) as UiNode,
					jsx("col", {
						role: "omp.bot.words",
						align: "center",
						gap: "xs",
						children: [
							jsx("text", { role: "omp.bot.hello", wrap: "none", children: `Hi, I'm ${bot.name}.` }),
							jsx("text", { role: "omp.bot.say", wrap: "none", children: bot.line }),
						],
					}) as UiNode,
				];
			},
		}) as UiNode,
	);
}

function buildStatusNode(bot: Bot): UiNode {
	return createRoot(() =>
		jsx("row", {
			role: `omp.bot.chat.${bot.tint}`,
			align: "center",
			gap: "sm",
			onAction: (act: string) => {
				if (act === "boop") bot.poke();
			},
			children: () => {
				bot.tick();
				const failed = !bot.active && bot.mood === "error";
				const asking = bot.active && bot.mood === "blocked" && bot.running.size > 0;
				const busy = bot.active && !asking && !failed;
				const items: UiNode[] = [drawAvatar("live", bot.id()) as UiNode];
				if (busy) {
					items.push(
						jsx("shimmer", {
							spans: [{ t: bot.line, s: "muted" }],
							mode: "classic",
							palette: { low: "dim", mid: "muted", high: "accent" },
							role: "omp.bot.say",
						}) as UiNode,
					);
				} else {
					items.push(
						jsx("text", {
							role: "omp.bot.say",
							wrap: "none",
							tone: asking ? "accent" : failed ? "error" : undefined,
							children: bot.line,
						}) as UiNode,
					);
				}
				return items;
			},
		}) as UiNode,
	);
}

function wrapRoleFor(block: UiNode): string | undefined {
	if ((block as unknown as Record<symbol, unknown>)[VOICE_MODE] === "thinking") return "skip";
	const role = String((block.props() as { role?: unknown }).role ?? "");
	if (role === "omp.advisor") return "skip";
	if (ASSISTANT_ROLES.has(role)) return "omp.bot.reply";
	if (role === "omp.user") return "omp.bot.you";
	if (role === "omp.custom") return "omp.bot.notice";
	return undefined;
}

class FallbackHero {
	bot: Bot;
	constructor(bot: Bot) {
		this.bot = bot;
	}
	invalidate() {}
	render(width: number) {
		return [` ◉ ${this.bot.name} · ${this.bot.line}`.replace(/\t/g, "  ").slice(0, width)];
	}
}

export default function ompBot(pi: ExtensionAPI) {
	const bot = new Bot();
	const state = {
		on: process.env.OMP_BOT !== "0",
	};
	let ui: ExtensionAPI["ui"] | undefined;
	let abort: (() => void) | undefined;
	let unlisten: (() => void) | undefined;
	let unregisterHook: (() => void) | undefined;

	pi.setLabel("Bot mode");

	const wrapped = new WeakMap<UiNode, UiNode>();
	const topNode = buildTopNode(bot, () => abort?.());
	const heroNode = buildHeroNode(bot);
	const statusNode = buildStatusNode(bot);

	function wrapBlock(block: UiNode): UiNode | undefined {
		const role = wrapRoleFor(block);
		if (role === "skip") return undefined;
		if (!role) return block;
		let node = wrapped.get(block);
		if (!node) {
			node = createRoot(dispose => {
				const el = jsx("col", { role, children: [block] }) as UiNode;
				effect(() => {
					if (isSettled(block)) settle(el);
				});
				block.onDispose(dispose);
				return el;
			});
			wrapped.set(block, node);
		}
		return node;
	}

	function installSurfaceHook() {
		unregisterHook?.();
		unregisterHook = registry().register({
			key: "omp-bot",
			order: 30,
			main(nodes) {
				bot.tick();
				if (!state.on) return nodes;
				if (bot.hero) return [topNode, heroNode];
				const out: UiNode[] = [topNode];
				for (const block of nodes) {
					const item = wrapBlock(block);
					if (item) out.push(item);
				}
				out.push(statusNode);
				return out;
			},
			dock(nodes) {
				if (!state.on) return nodes;
				return nodes.filter(node => {
					const role = String((node.props() as { role?: unknown }).role ?? "");
					return role !== "omp.working" && role !== "omp.loader";
				});
			},
		});
	}

	function mount() {
		if (!ui) return;
		installSurfaceHook();
		ui.setWidget(
			"omp-bot",
			state.on
				? (tui: { requestRender?: () => void }) => {
						bot.tui = tui;
						return new FallbackHero(bot);
					}
				: undefined,
		);
	}

	function attach(ctx: Parameters<Parameters<ExtensionAPI["on"]>[1]>[1]) {
		ui = ctx.ui;
		const c = ctx as unknown as { setTimeout?: (fn: () => void, ms: number) => unknown; clearTimer?: (t: unknown) => void };
		bot.clock = typeof c.setTimeout === "function" && typeof c.clearTimer === "function" ? (c as typeof TIMERS) : TIMERS;
		abort = () => {
			bot.stopped = true;
			ctx.abort();
		};
	}

	function listen() {
		unlisten?.();
		unlisten = ui?.onTerminalInput(data => {
			if (state.on && typeof data === "string" && data.length > 0 && data[0] !== "\x1b") bot.type();
		});
	}

	function begin(_event: unknown, ctx: Parameters<Parameters<ExtensionAPI["on"]>[1]>[1]) {
		const c = ctx as unknown as { agent?: { kind?: string }; mode?: string; sessionManager?: { getEntries?: () => { type?: string }[] } };
		if (c.agent?.kind === "sub" || c.mode !== "tui") return;
		attach(ctx);
		bot.hero = !c.sessionManager?.getEntries?.().some(entry => entry.type === "message");
		listen();
		mount();
		bot.live = true;
		bot.publish();
		bot.nap();
	}

	pi.on("session_start", begin);
	pi.on("session_switch", begin);

	pi.on("session_shutdown", async () => {
		bot.stopTimers();
		unlisten?.();
		unlisten = undefined;
		unregisterHook?.();
		unregisterHook = undefined;
		bot.unpublish();
	});

	pi.registerCommand("bot", {
		description: "Bot mode: a small pixel bot that works for you; /bot toggles it, /bot name NAME renames it",
		handler: async (args, ctx) => {
			const parts = String(args ?? "").trim().split(/\s+/).filter(Boolean);
			if (parts[0] === "name" && parts[1]) {
				bot.rename(parts.slice(1).join(" "));
				bot.set(bot.mood, `Hi, I'm ${bot.name}.`);
			} else {
				state.on = !state.on;
			}
			attach(ctx);
			mount();
			bot.render();
		},
	});

	pi.on("before_agent_start", async (_event, ctx) => {
		if ((ctx as unknown as { agent?: { kind?: string } }).agent?.kind !== "sub") bot.submitted = Date.now();
	});

	pi.on("agent_start", async (_event, ctx) => {
		if ((ctx as unknown as { agent?: { kind?: string } }).agent?.kind === "sub") return;
		bot.cancel("settle");
		bot.cancel("nap");
		bot.turnStart = bot.submitted || Date.now();
		bot.submitted = 0;
		bot.active = true;
		bot.stopped = false;
		bot.running.clear();
		bot.intents.clear();
		if (bot.hero) {
			bot.hero = false;
			mount();
		}
		bot.set("thinking", pick(THINKING, bot.turnStart));
	});

	pi.on("message_update", async (event, ctx) => {
		if ((ctx as unknown as { agent?: { kind?: string } }).agent?.kind === "sub") return;
		const ae = (event as { assistantMessageEvent?: { type?: string; toolCall?: { id?: string; arguments?: Record<string, unknown> } } }).assistantMessageEvent;
		if (ae?.type === "toolcall_end" && ae.toolCall?.id) {
			const args = ae.toolCall.arguments;
			const step = cleanStep(args && typeof args === "object" ? (args.i ?? args.toolSummary) : undefined);
			if (step) bot.intents.set(ae.toolCall.id, step);
		}
		if (!bot.active || bot.running.size > 0) return;
		const kind = ae?.type;
		if (kind === "text_delta" || kind === "text_start") bot.set("talking", "Typing…");
		else if (kind === "thinking_delta" || kind === "thinking_start") bot.set("thinking", bot.mood === "thinking" ? bot.line : pick(THINKING, Date.now()));
	});

	pi.on("tool_execution_start", async (event, ctx) => {
		if ((ctx as unknown as { agent?: { kind?: string } }).agent?.kind === "sub") return;
		const ev = event as { toolCallId: string; toolName: string; intent?: unknown; args?: unknown };
		const captured = bot.intents.get(ev.toolCallId);
		bot.intents.delete(ev.toolCallId);
		const label = stepOf(ev, captured) || (DOING[ev.toolName] ?? pick(WORKING, bot.turnStart + bot.running.size));
		const mood = TOOL_MOOD[ev.toolName] ?? "working";
		bot.running.set(ev.toolCallId, { mood, label });
		bot.set(mood, label);
	});

	pi.on("tool_execution_end", async (event, ctx) => {
		if ((ctx as unknown as { agent?: { kind?: string } }).agent?.kind === "sub") return;
		const ev = event as { toolCallId: string; isError?: boolean };
		bot.running.delete(ev.toolCallId);
		bot.intents.delete(ev.toolCallId);
		if (ev.isError) {
			bot.set("error", "A step failed");
			return;
		}
		const left = [...bot.running.values()].at(-1);
		bot.set(left ? left.mood : "thinking", left ? left.label : pick(THINKING, Date.now()));
	});

	pi.on("agent_end", async (event, ctx) => {
		if ((ctx as unknown as { agent?: { kind?: string } }).agent?.kind === "sub") return;
		const ev = event as { willContinue?: boolean; messages?: { role?: string; stopReason?: string; errorMessage?: string }[] };
		if (ev.willContinue) {
			bot.set("thinking", pick(THINKING, Date.now()));
			return;
		}
		bot.active = false;
		bot.running.clear();
		bot.intents.clear();
		bot.nap();
		const final = ev.messages?.findLast(message => message.role === "assistant");
		const reason = final?.stopReason;
		if (reason === "aborted" && !bot.stopped && ctx.hasPendingMessages()) return;
		if (bot.stopped || reason === "aborted") {
			bot.set("idle", "Stopped. Ready when you are.");
			return;
		}
		if (reason === "error" || reason === "length") {
			bot.set("error", final?.errorMessage || "The reply ended early — check the transcript");
			return;
		}
		bot.set("happy", pick(IDLE, Date.now()));
		bot.after("settle", SETTLE_MS, () => {
			if (!bot.active && bot.mood === "happy") bot.set("idle", bot.line);
		});
	});
}
