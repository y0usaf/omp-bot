import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import {
	computed,
	createRoot,
	derivedNode,
	effect,
	isSettled,
	jsx,
	settle,
	signal,
	UiNode,
	untrack,
} from "@oh-my-pi/pi-tui";
import { renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { avatarOf, drawAvatar, fnv } from "./avatar.ts";
import { STATE } from "./paths.ts";

const HOOKS = Symbol.for("finix.omp.nativeSurfaceHooks");
const VOICE_MODE = Symbol.for("finix.omp-work-fold.voiceMode");
const WORK_BLOCKS = Symbol.for("finix.omp-work-fold.blocks");
const NAP_MS = Number(process.env.OMP_BOT_NAP_MS) || 45000;
const HISTORY_CHUNK = 40;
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
	wait: "Waiting on results",
	ask: "Needs your input",
};
const TOOL_MOOD: Record<string, string> = {
	ask: "blocked",
	web_search: "searching",
	read: "searching",
	grep: "searching",
	glob: "searching",
	find: "searching",
	ast_grep: "searching",
	lsp: "searching",
	web_fetch: "searching",
	fetch: "searching",
	edit: "writing",
	write: "writing",
	ast_edit: "writing",
	wait: "waiting",
	message_helper: "sending",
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
const MORPH_MS = 200;
const PHONE_LOOKS: Record<string, string> = { thinking: "working", streaming: "working", working: "working", searching: "working", writing: "working", waiting: "working", sending: "working", blocked: "blocked", finished: "finished", failed: "failed", "poke-spin": "poke", "poke-bounce": "poke", "poke-nod": "poke" };
const MOOD_FILE = process.env.OMP_BOT_NAME && process.env.TERN_PANE ? join(STATE, "bots", process.env.OMP_BOT_NAME, "mood") : undefined;
const POKES = ["spin", "bounce", "nod"];
const POKE_MS = 1000;
const CHEER_MS: Record<string, number> = { "poke-spin": 900, "poke-bounce": 650, "poke-nod": 550 };
const FIDGET_S = [17, 23, 29];
const STILL = !!process.env.OMP_BOT_STILL && process.env.OMP_BOT_STILL !== "0";
const KEYS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ";
const TIMERS = {
	setTimeout: (fn: () => void, ms: number) => setTimeout(fn, ms),
	clearTimer: (timer: unknown) => clearTimeout(timer as ReturnType<typeof setTimeout>),
};
const GAP_MS = 15 * 60 * 1000;
const MAX_STEP = 60;
const ASSISTANT_ROLES = new Set(["omp.assistant", "omp.assistant.rewound"]);

type NativeNodesTransform = (nodes: readonly UiNode[]) => readonly UiNode[];
interface NativeSurfaceHook {
	readonly key: string;
	readonly order?: number;
	readonly main?: NativeNodesTransform;
	readonly dock?: NativeNodesTransform;
	readonly layer?: NativeNodesTransform;
}
interface NativeSurfaceHookRegistry {
	list: readonly NativeSurfaceHook[];
	readonly listeners: Set<() => void>;
	register(hook: NativeSurfaceHook): () => void;
}

interface AskedQuestion {
	question: string;
	options?: string[];
	selectedOptions?: string[];
	customInput?: string;
	redirect?: boolean;
	timedOut?: boolean;
	note?: string;
}

interface EventInfo {
	action: string;
	name: string;
	bot?: string;
	ts?: number;
}

interface SessionEntryLike {
	type?: string;
	timestamp?: string;
	message?: {
		role?: string;
		content?: unknown;
		toolCallId?: string;
		isError?: boolean;
		details?: unknown;
	};
}

interface SessionManagerLike {
	getEntries?: () => SessionEntryLike[];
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

function propsOf(node: UiNode): Record<string, unknown> {
	return node.props() as Record<string, unknown>;
}

function roleOf(node: UiNode): string {
	return String(propsOf(node).role ?? "");
}

function when(ts: number, hour12?: boolean, now = new Date()): string {
	const at = new Date(ts);
	const time = at.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", hour12 });
	if (at.toDateString() === now.toDateString()) return `Today ${time}`;
	const yesterday = new Date(now);
	yesterday.setDate(now.getDate() - 1);
	if (at.toDateString() === yesterday.toDateString()) return `Yesterday ${time}`;
	const day: Intl.DateTimeFormatOptions =
		at.getFullYear() === now.getFullYear()
			? { weekday: "short", month: "short", day: "numeric" }
			: { month: "short", day: "numeric", year: "numeric" };
	return `${at.toLocaleDateString([], day)} ${time}`;
}

function apart(ts: number, previous: number | undefined): boolean {
	return previous === undefined || ts - previous >= GAP_MS || new Date(ts).toDateString() !== new Date(previous).toDateString();
}

function textKey(value: unknown): string {
	return String(value ?? "").trim().slice(0, 200);
}

function firstText(content: unknown): string {
	if (typeof content === "string") return content;
	const list = Array.isArray(content) ? content : [];
	const part = list.find((p): p is { type?: string; text?: string } => typeof p === "object" && p !== null && (p as { type?: string }).type === "text");
	return typeof part?.text === "string" ? part.text : "";
}

function entryText(entry: SessionEntryLike): string {
	return entry?.type === "message" && (entry.message?.role === "user" || entry.message?.role === "assistant")
		? firstText(entry.message.content)
		: "";
}

function bodyText(node: UiNode): string {
	const p = propsOf(node);
	if (node.kind === "md" && typeof p.text === "string") return p.text;
	for (const child of node.children()) {
		const body = bodyText(child);
		if (body) return body;
	}
	return "";
}

function headText(node: UiNode): string {
	const head = propsOf(node).head;
	if (!Array.isArray(head)) return "";
	return head.map(part => (typeof part === "object" && part !== null && typeof (part as { t?: unknown }).t === "string" ? (part as { t: string }).t : "")).join("").trim();
}

function asked(details: unknown): AskedQuestion[] | undefined {
	if (!details || typeof details !== "object") return undefined;
	const d = details as Record<string, unknown>;
	if (d.chatRedirect === true) {
		return (Array.isArray(d.questions) ? d.questions : []).map(question => ({ question: String(question), redirect: true }));
	}
	if (Array.isArray(d.results)) {
		return d.results.every(q => typeof (q as AskedQuestion)?.question === "string" && Array.isArray((q as AskedQuestion).selectedOptions))
			? (d.results as AskedQuestion[])
			: undefined;
	}
	return typeof d.question === "string" && Array.isArray(d.selectedOptions) ? [d as unknown as AskedQuestion] : undefined;
}

class Clock {
	session: SessionManagerLike | undefined;
	read = 0;
	texts = new Map<string, number[]>();
	calls = new Map<string, number>();
	answers: Map<string, AskedQuestion[]>;

	constructor(session: SessionManagerLike | undefined, answers: Map<string, AskedQuestion[]>) {
		this.session = session;
		this.answers = answers;
	}

	sync() {
		const entries = this.session?.getEntries?.() ?? [];
		for (; this.read < entries.length; this.read++) {
			const entry = entries[this.read];
			const ts = Date.parse(entry?.timestamp ?? "");
			if (entry?.type === "message" && entry.message?.role === "toolResult" && !entry.message.isError && entry.message.toolCallId) {
				const q = asked(entry.message.details);
				if (q) this.answers.set(entry.message.toolCallId, q);
			}
			if (!Number.isFinite(ts)) continue;
			if (entry.message?.role === "assistant" && Array.isArray(entry.message.content)) {
				for (const part of entry.message.content) {
					if (typeof part === "object" && part !== null && (part as { type?: string }).type === "toolCall" && typeof (part as { id?: unknown }).id === "string") {
						this.calls.set((part as { id: string }).id, ts);
					}
				}
			}
			const key = textKey(entryText(entry));
			if (!key) continue;
			const list = this.texts.get(key);
			if (list) list.push(ts);
			else this.texts.set(key, [ts]);
		}
	}

	find(node: UiNode): number | undefined {
		const call = propsOf(node).key;
		if (typeof call === "string" && this.calls.has(call)) return this.calls.get(call);
		return this.texts.get(textKey(bodyText(node)))?.pop();
	}
}

function phoneLook(state: string): string {
	return PHONE_LOOKS[state] ?? "rest";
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
	mood: string;
	line: string;
	hero: boolean;
	turnStart: number;
	submitted: number;
	active: boolean;
	running: Map<string, { mood: string; label: string }>;
	intents: Map<string, string>;
	tui: { requestRender?: () => void } | undefined;
	clock: { setTimeout: (fn: () => void, ms: number) => unknown; clearTimer: (timer: unknown) => void } | undefined;
	pokeState: string | undefined;
	cheer: string | undefined;
	pokes: number;
	moodAt: number;
	awake: [string, string, number?];
	timers: Record<string, unknown>;
	published = "";
	shown = { state: "", layer: "a", prev: "", phone: "c", phonePrev: "", at: 0 };
	tick = signal(0);

	constructor() {
		this.name = process.env.OMP_BOT_NAME || "Pip";
		this.look = avatarOf(this.name, process.env.OMP_BOT_TINT);
		this.tint = this.look.tint;
		this.mood = "idle";
		this.line = pick(IDLE, Date.now());
		this.hero = true;
		this.turnStart = 0;
		this.submitted = 0;
		this.active = false;
		this.running = new Map();
		this.intents = new Map();
		this.tui = undefined;
		this.clock = undefined;
		this.pokeState = undefined;
		this.pokes = 0;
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
		this.tick.set(this.tick.peek() + 1);
		this.tui?.requestRender?.();
		this.publish();
	}

	publish() {
		if (!MOOD_FILE) return;
		const state = !this.active && (this.mood === "drowsy" || this.mood === "sleep") ? "sleepy" : (this.pokeState ?? this.markState());
		if (state === "finished" || state === "failed") this.after("publish", Math.max(0, SETTLE_MS - (Date.now() - this.moodAt)) + 50, () => this.publish());
		if (state === this.published) return;
		this.published = state;
		try {
			writeFileSync(`${MOOD_FILE}.tmp`, `${state}\n`);
			renameSync(`${MOOD_FILE}.tmp`, MOOD_FILE);
			process.stdout.write(`\x1b]1;${state}\x07`);
		} catch {}
	}

	id() {
		return process.env.OMP_BOT_NAME || this.name;
	}

	markState() {
		if (this.active) return MARK_STATE[this.mood] ?? "working";
		if (Date.now() - this.moodAt >= SETTLE_MS) return "idle";
		return this.mood === "happy" ? "finished" : this.mood === "error" ? "failed" : "idle";
	}

	liveState() {
		if (this.pokeState) return this.pokeState;
		if (!this.active && (this.mood === "drowsy" || this.mood === "sleep")) return "settle";
		return this.cheer ?? this.markState();
	}

	liveRole() {
		const want = this.liveState();
		const now = Date.now();
		const shown = this.shown;
		if (want === "finished" || want === "failed") this.after("settled", Math.max(0, SETTLE_MS - (now - this.moodAt)) + 50, () => this.render());
		if (!shown.state || STILL || !this.clock) {
			shown.state = want;
			shown.at = now;
		} else if (want !== shown.state) {
			const wait = shown.at + MORPH_MS - now;
			if (wait <= 0) {
				if (phoneLook(want) !== phoneLook(shown.state)) {
					shown.phonePrev = phoneLook(shown.state);
					shown.phone = shown.phone === "c" ? "d" : "c";
				} else shown.phonePrev = "";
				shown.prev = shown.state;
				shown.state = want;
				shown.layer = shown.layer === "a" ? "b" : "a";
				shown.at = now;
				this.after("morph", MORPH_MS, () => this.render());
			} else this.after("morph", wait, () => this.render());
		} else if (shown.prev && now - shown.at >= MORPH_MS) {
			shown.prev = "";
			shown.phonePrev = "";
		}
		return `${shown.layer}${shown.prev ? `.${shown.prev}` : ""}/${shown.phone}${shown.phonePrev ? `:${shown.phonePrev}` : ""}/${shown.state}`;
	}

	cheerUp(state: string) {
		if (STILL) return;
		this.cheer = state;
		this.after("cheer", CHEER_MS[state] ?? POKE_MS, () => {
			this.cheer = undefined;
			this.render();
		});
		this.render();
	}

	fidget() {
		if (STILL) return;
		this.after("fidget", FIDGET_S[fnv(this.id()) % FIDGET_S.length]! * 1000, () => {
			if (!this.active && !this.pokeState && !this.cheer && this.mood !== "drowsy" && this.mood !== "sleep" && this.markState() === "idle") this.cheerUp((fnv(this.id()) + Math.floor(Date.now() / 1000)) % 2 ? "poke-nod" : "poke-bounce");
			this.fidget();
		});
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
		const slept = this.mood === "sleep";
		this.mood = mood;
		this.line = line;
		this.moodAt = at ?? Date.now();
		if (slept) this.cheerUp("poke-nod");
		this.render();
	}

	poke() {
		this.wake();
		if (!this.active) {
			this.pokeState = `poke-${POKES[this.pokes++ % POKES.length]}`;
			this.after("poke", POKE_MS, () => {
				this.pokeState = undefined;
				this.render();
			});
		}
		this.render();
		if (!this.active) this.nap();
	}

	type() {
		this.wake();
		if (!this.active) this.nap();
	}
}

function buildDockView(bot: Bot, status: UiNode): UiNode {
	bot.tick();
	if (!bot.hero) return status;
	return jsx("col", {
		role: `omp.bot.hero.${bot.tint}`,
		align: "center",
		gap: "sm",
		children: [
			drawAvatar("hero", bot.id(), false) as UiNode,
			jsx("col", {
				role: "omp.bot.words",
				align: "center",
				gap: "xs",
				children: [
					jsx("text", { role: "omp.bot.hello", wrap: "none", text: `Hi, I'm ${bot.name}.` }),
					jsx("text", { role: "omp.bot.say", wrap: "none", text: bot.line }),
				],
			}) as UiNode,
		],
	}) as UiNode;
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
				return [drawAvatar("live", bot.id(), true, bot.liveRole()) as UiNode, jsx("text", { text: "\u00a0", wrap: "none" }) as UiNode];
			},
		}) as UiNode,
	);
}

function unsaid(child: UiNode): boolean {
	const p = propsOf(child);
	return String(p.role ?? "").startsWith("omp.thinking") || p.stream === true;
}

function says(child: UiNode): boolean {
	return child.kind === "md" || child.kind === "image" || child.key() === "error" || roleOf(child) === "omp.error";
}

function isHiddenNode(node: UiNode): boolean {
	const p = propsOf(node);
	if (p.hidden === true) return true;
	const role = String(p.role ?? "");
	if (node.kind === "col" && !role.startsWith("omp.bot.") && node.children().length === 0) return true;
	return false;
}

function eventInfo(block: UiNode): EventInfo | undefined {
	if (roleOf(block) !== "omp.user.collab") return undefined;
	const name = headText(block).match(/^«(.+?)»/)?.[1]?.trim();
	if (name) return { action: "Message from", name };
	return undefined;
}

function expandDetailNode(block: UiNode): UiNode {
	if (block.kind === "card") {
		return derivedNode(block, p => ({ ...p, collapsible: false, collapsed: false, preview: undefined }));
	}
	const children = block.children();
	if (children.length === 1 && children[0]!.kind === "card") {
		return derivedNode(children[0]!, p => ({ ...p, collapsible: false, collapsed: false, preview: undefined }));
	}
	return block;
}

function createBotEvent(block: UiNode, info: EventInfo): UiNode {
	const look = avatarOf(info.name);
	return createRoot(dispose => {
		const open = signal(false);
		const detail = computed(() => {
			if (!open()) return undefined;
			return jsx("col", {
				role: "omp.bot.event.detail",
				children: [expandDetailNode(block)],
			}) as UiNode;
		});
		const node = jsx("col", {
			role: `omp.bot.eventbox.${look.tint}`,
			align: "center",
			gap: "xs",
			children: () => {
				const isOpen = open();
				const title = isOpen ? "Hide full message" : "Show full message";
				const header = jsx("row", {
					role: "omp.bot.event.row",
					align: "center",
					justify: "center",
					gap: "xs",
					actions: { click: "toggle-event" },
					title,
					aria: title,
					onAction: (act: string) => {
						if (act === "toggle-event") open.set(!open.peek());
					},
					children: [
						jsx("text", { role: "omp.bot.event.action", wrap: "none", text: info.action }),
						jsx("col", { role: "omp.bot.event.avatar", children: [drawAvatar("event", info.bot || info.name, false)] }),
						jsx("text", { role: "omp.bot.event.name", truncate: "end", shrink: 1, text: info.name }),
						jsx("text", { role: "omp.bot.event.more", wrap: "none", text: isOpen ? "⌃" : "›" }),
					],
				}) as UiNode;
				const body = detail();
				return body ? [header, body] : [header];
			},
		}) as UiNode;
		effect(() => {
			if (isSettled(block)) settle(node);
		});
		block.onDispose(dispose);
		return node;
	});
}

function buildAnsweredNode(questions: readonly AskedQuestion[], tint: string): UiNode {
	const parts: UiNode[] = [];
	for (const q of questions) {
		const options = Array.isArray(q.options) ? q.options : [];
		const chosen = q.selectedOptions ?? [];
		const picks: [string, string][] = options.flatMap((label, i) => (chosen.includes(label) ? [[KEYS[i] ?? "•", label]] : []));
		for (const label of chosen) if (!options.includes(label)) picks.push(["•", label]);
		if (typeof q.customInput === "string") picks.push([KEYS[options.length] ?? "•", q.customInput]);
		const rows = picks.map(([key, label]) =>
			jsx("row", {
				role: "omp.bot.asked.pick",
				align: "center",
				gap: "sm",
				children: [
					jsx("badge", { text: key, tone: "accent" }),
					jsx("text", { text: label, wrap: "word", shrink: 1 }),
				],
			}) as UiNode,
		);
		const notes = [
			q.redirect ? "Talked it over in chat instead" : undefined,
			!q.redirect && rows.length === 0 ? "Nothing picked" : undefined,
			q.timedOut ? "Picked automatically when the question timed out" : undefined,
			typeof q.note === "string" && q.note ? q.note : undefined,
		].filter((n): n is string => typeof n === "string");
		parts.push(jsx("text", { role: "omp.bot.asked.q", wrap: "word", text: q.question }) as UiNode);
		parts.push(...rows);
		for (const note of notes) {
			parts.push(jsx("text", { role: "omp.bot.asked.note", wrap: "word", tone: "muted", text: note }) as UiNode);
		}
	}
	return jsx("col", {
		role: `omp.bot.answer.${tint}`,
		children: [jsx("card", { role: "omp.bot.asked", children: parts })],
	}) as UiNode;
}

function createBotAnswer(block: UiNode, questions: readonly AskedQuestion[], tint: string): UiNode {
	return createRoot(dispose => {
		const node = buildAnsweredNode(questions, tint);
		effect(() => {
			if (isSettled(block)) settle(node);
		});
		block.onDispose(dispose);
		return node;
	});
}

interface ReplyEntry {
	readonly kind: "reply";
	readonly block: UiNode;
	readonly node: UiNode;
	readonly shows: () => boolean;
}

interface WrappedEntry {
	readonly kind: "you" | "notice" | "event" | "answer" | "raw";
	readonly block: UiNode;
	readonly node: UiNode;
	readonly info?: EventInfo;
}

type ShownEntry = ReplyEntry | WrappedEntry;

function createBotReply(block: UiNode): ReplyEntry {
	return createRoot(dispose => {
		const filtered = computed(() => block.children().filter(child => !unsaid(child)));
		const shows = computed(() => filtered().some(says));
		const view = new UiNode(block.kind, block.handlers as Record<string, unknown>, undefined, {
			props: block.props as never,
			children: filtered,
			key: block.key,
			reveal: block.reveal,
			scroll: block.scroll,
		});
		const node = jsx("col", { role: "omp.bot.reply", children: [view] }) as UiNode;
		effect(() => {
			if (isSettled(block)) settle(node);
		});
		block.onDispose(dispose);
		return { kind: "reply", block, node, shows };
	});
}

function createMarked(block: UiNode, role: string): UiNode {
	return createRoot(dispose => {
		const node = jsx("col", { role, children: [block] }) as UiNode;
		effect(() => {
			if (isSettled(block)) settle(node);
		});
		block.onDispose(dispose);
		return node;
	});
}

function hasWorkingChild(node: UiNode): boolean {
	if (roleOf(node) === "omp.working") return true;
	if (roleOf(node) === "omp.hud.status") {
		return node.children().some(child => roleOf(child) === "omp.working");
	}
	return false;
}

function filterActivityNode(node: UiNode): UiNode {
	return createRoot(dispose => {
		const filtered = computed(() => node.children().filter(child => !hasWorkingChild(child)));
		const props = computed(() => {
			const p = propsOf(node);
			if (filtered().length === 0) return { ...p, role: undefined };
			return p;
		});
		const view = new UiNode(node.kind, node.handlers as Record<string, unknown>, undefined, {
			props: props as never,
			children: filtered,
			key: node.key,
			reveal: node.reveal,
			scroll: node.scroll,
		});
		node.onDispose(dispose);
		return view;
	});
}

function expandBlocks(nodes: readonly UiNode[], answers: Map<string, AskedQuestion[]>): UiNode[] {
	const out: UiNode[] = [];
	for (const block of nodes) {
		const getter = (block as unknown as Record<symbol, unknown>)[WORK_BLOCKS];
		if (typeof getter === "function") {
			const inner = (getter as () => readonly UiNode[])();
			if (propsOf(block).hidden === true) {
				for (const child of inner) {
					const key = child.key();
					if ((typeof key === "string" && answers.has(key)) || roleOf(child) === "omp.custom" || eventInfo(child)) {
						out.push(child);
					}
				}
				continue;
			}
		}
		out.push(block);
	}
	return out;
}

export default function ompBot(pi: ExtensionAPI) {
	const bot = new Bot();
	const state = {
		on: process.env.OMP_BOT !== "0",
		clock: undefined as Clock | undefined,
	};
	const answers = new Map<string, AskedQuestion[]>();
	const answersTick = signal(0);
	let ui: ExtensionAPI["ui"] | undefined;
	let unlisten: (() => void) | undefined;
	let unregisterHook: (() => void) | undefined;

	pi.setLabel("Bot mode");
	let unregisterPresenter: (() => void) | undefined =
		typeof pi.registerTranscriptPresenter === "function"
			? pi.registerTranscriptPresenter(block => {
					if (!state.on) return undefined;
					if (block.type === "toolCall" && block.toolName !== "ask") return { compact: {} };
					return undefined;
				})
			: undefined;

	const replies = new WeakMap<UiNode, ReplyEntry>();
	const wrapped = new WeakMap<UiNode, { entry: WrappedEntry; questions?: readonly AskedQuestion[] }>();
	const events = new WeakMap<UiNode, EventInfo | null>();
	const stamps = new WeakMap<UiNode, number | null>();
	const times = new WeakMap<UiNode, { ts: number; user: boolean; node: UiNode }>();
	const mores = new WeakMap<UiNode, UiNode>();
	const dockFiltered = new WeakMap<UiNode, UiNode>();

	const statusNode = buildStatusNode(bot);

	const extraHistory = signal(0);
	let pageInitialized = false;
	let pageRestored = 0;
	let initialStart = 0;
	const historyNode = createRoot(() =>
		jsx("row", {
			role: "omp.bot.history",
			justify: "center",
			actions: { click: "earlier" },
			aria: "Show earlier messages",
			onAction: (act: string) => {
				if (act === "earlier") {
					extraHistory.set(extraHistory.peek() + HISTORY_CHUNK);
				}
			},
			children: [jsx("text", { text: "Show earlier messages", tone: "muted" })],
		}) as UiNode,
	);

	function resetPaging() {
		pageInitialized = false;
		pageRestored = 0;
		initialStart = 0;
		extraHistory.set(0);
	}

	function shownFor(block: UiNode): ShownEntry | undefined {
		if ((block as unknown as Record<symbol, unknown>)[VOICE_MODE] === "thinking") return undefined;
		const role = roleOf(block);
		if (role === "omp.advisor") return undefined;
		const callKey = block.key();
		if (typeof callKey === "string") {
			const q = answers.get(callKey);
			if (q) {
				let cached = wrapped.get(block);
				if (!cached || cached.questions !== q) {
					const node = createBotAnswer(block, q, bot.tint);
					cached = { entry: { kind: "answer", block, node }, questions: q };
					wrapped.set(block, cached);
				}
				return cached.entry;
			}
		}
		if (ASSISTANT_ROLES.has(role)) {
			let entry = replies.get(block);
			if (!entry) {
				entry = createBotReply(block);
				replies.set(block, entry);
			}
			return entry;
		}
		let ev = events.get(block);
		if (ev === undefined) {
			ev = eventInfo(block) ?? null;
			events.set(block, ev);
		}
		if (ev) {
			let cached = wrapped.get(block);
			if (!cached) {
				const node = createBotEvent(block, ev);
				cached = { entry: { kind: "event", block, node, info: ev } };
				wrapped.set(block, cached);
			}
			return cached.entry;
		}
		if (role === "omp.user") {
			let cached = wrapped.get(block);
			if (!cached) {
				const node = createMarked(block, "omp.bot.you");
				cached = { entry: { kind: "you", block, node } };
				wrapped.set(block, cached);
			}
			return cached.entry;
		}
		if (role === "omp.custom") {
			let cached = wrapped.get(block);
			if (!cached) {
				const node = createMarked(block, "omp.bot.notice");
				cached = { entry: { kind: "notice", block, node } };
				wrapped.set(block, cached);
			}
			return cached.entry;
		}
		if (isHiddenNode(block)) return undefined;
		return { kind: "raw", block, node: block };
	}

	function isVisible(entry: ShownEntry): boolean {
		if (entry.kind === "reply") return entry.shows();
		if (entry.kind === "raw") return !isHiddenNode(entry.block);
		return true;
	}

	function stampOf(entry: ShownEntry, restoring: boolean): number | undefined {
		const block = entry.block;
		if (stamps.has(block)) return stamps.get(block) ?? undefined;
		const ts =
			(entry.kind === "event" ? entry.info?.ts : undefined) ??
			(restoring ? (state.clock?.find(block) ?? (bot.hero ? Date.now() : null)) : Date.now());
		stamps.set(block, ts);
		return ts ?? undefined;
	}

	function moreOf(block: UiNode): UiNode {
		let more = mores.get(block);
		if (!more) {
			more = createRoot(() => jsx("col", { role: "omp.bot.more" }) as UiNode);
			mores.set(block, more);
		}
		return more;
	}

	function timeOf(block: UiNode, ts: number, user: boolean): UiNode {
		let cached = times.get(block);
		if (!cached || cached.ts !== ts || cached.user !== user) {
			const node = createRoot(() =>
				jsx("text", {
					text: when(ts),
					role: user ? "omp.bot.time.you" : "omp.bot.time.reply",
					wrap: "none",
				}) as UiNode,
			);
			cached = { ts, user, node };
			times.set(block, cached);
		}
		return cached.node;
	}

	function installSurfaceHook() {
		unregisterHook?.();
		unregisterHook = registry().register({
			key: "omp-bot",
			order: 15,
			main(rawNodes) {
				bot.tick();
				answersTick();
				if (!state.on) return rawNodes;
				if (rawNodes.length === 0) {
					if (pageInitialized) {
						pageInitialized = false;
						pageRestored = 0;
						initialStart = 0;
						if (extraHistory.peek() !== 0) queueMicrotask(() => extraHistory.set(0));
					}
					return rawNodes;
				}
				state.clock?.sync();
				const blocks = expandBlocks(rawNodes, answers);
				if (!pageInitialized && blocks.length > 0) {
					pageInitialized = true;
					pageRestored = blocks.length;
					initialStart = Math.max(0, blocks.length - HISTORY_CHUNK);
				}
				const start = Math.max(0, initialStart - extraHistory());
				for (let i = blocks.length - 1; i >= start; i--) {
					const item = shownFor(blocks[i]!);
					if (item && item.kind !== "raw" && isVisible(item)) {
						stampOf(item, i < pageRestored);
					}
				}
				const shownBlocks: UiNode[] = [];
				if (start > 0) shownBlocks.push(historyNode);
				let last: number | undefined;
				let previous: ShownEntry | undefined;
				for (let i = start; i < blocks.length; i++) {
					const item = shownFor(blocks[i]!);
					if (!item) continue;
					if (!isVisible(item)) continue;
					if (item.kind === "raw") {
						shownBlocks.push(item.node);
						continue;
					}
					const ts = stampOf(item, i < pageRestored);
					const separated = ts !== undefined && apart(ts, last);
					if (separated) shownBlocks.push(timeOf(item.block, ts, item.kind === "you"));
					if (ts !== undefined) last = ts;
					if (item.kind === "reply" && previous?.kind === "reply" && !separated) {
						shownBlocks.push(moreOf(item.block));
					}
					previous = item;
					shownBlocks.push(item.node);
				}
				return shownBlocks;
			},
			dock(nodes) {
				bot.tick();
				if (!state.on) return nodes;
				return nodes.map(node => {
					if (roleOf(node) !== "omp.hud.activity") return node;
					let filtered = dockFiltered.get(node);
					if (!filtered) {
						filtered = filterActivityNode(node);
						dockFiltered.set(node, filtered);
					}
					return filtered;
				});
			},
		});
	}

	function mount() {
		if (!ui) return;
		installSurfaceHook();
		ui.setWidget("omp-bot-top", state.on ? () => jsx("col", { role: `omp.bot.top/${bot.id()}` }) : undefined);
		ui.setWidget(
			"omp-bot",
			state.on
				? (tui: { requestRender?: () => void }) => {
						bot.tui = tui;
						return () => buildDockView(bot, statusNode);
					}
				: undefined,
		);
		ui.setWidget(
			"omp-bot-floor",
			state.on && bot.hero ? () => jsx("text", { text: "\u00a0", role: "omp.bot.floor" }) : undefined,
			{ placement: "belowEditor" },
		);
	}

	function attach(ctx: Parameters<Parameters<ExtensionAPI["on"]>[1]>[1]) {
		ui = ctx.ui;
		const c = ctx as unknown as { setTimeout?: (fn: () => void, ms: number) => unknown; clearTimer?: (t: unknown) => void };
		bot.clock = typeof c.setTimeout === "function" && typeof c.clearTimer === "function" ? (c as typeof TIMERS) : TIMERS;
	}

	function listen() {
		unlisten?.();
		unlisten = ui?.onTerminalInput(data => {
			if (state.on && typeof data === "string" && data.length > 0 && data[0] !== "\x1b") bot.type();
		});
	}

	function begin(_event: unknown, ctx: Parameters<Parameters<ExtensionAPI["on"]>[1]>[1]) {
		const c = ctx as unknown as { agent?: { kind?: string }; mode?: string; sessionManager?: SessionManagerLike };
		if (c.agent?.kind === "sub" || c.mode !== "tui") return;
		attach(ctx);
		resetPaging();
		bot.hero = !c.sessionManager?.getEntries?.().some(entry => entry.type === "message");
		state.clock = new Clock(c.sessionManager, answers);
		state.clock.sync();
		listen();
		mount();
		bot.nap();
		bot.fidget();
		if (!bot.hero) bot.cheerUp("poke-spin");
	}

	pi.on("session_start", begin);
	pi.on("session_switch", begin);

	pi.on("session_shutdown", async () => {
		bot.stopTimers();
		unlisten?.();
		unlisten = undefined;
		unregisterHook?.();
		unregisterHook = undefined;
		unregisterPresenter?.();
		unregisterPresenter = undefined;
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
		bot.cancel("poke");
		bot.pokeState = undefined;
		if (!bot.active) bot.cheerUp("poke-bounce");
		bot.turnStart = bot.submitted || Date.now();
		bot.submitted = 0;
		bot.active = true;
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
		const ev = event as { toolCallId: string; isError?: boolean; result?: { details?: unknown; isError?: boolean } };
		bot.running.delete(ev.toolCallId);
		bot.intents.delete(ev.toolCallId);
		if (!ev.isError && !ev.result?.isError) {
			const q = asked(ev.result?.details);
			if (q) {
				answers.set(ev.toolCallId, q);
				answersTick.set(answersTick.peek() + 1);
			}
		}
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
		if (reason === "aborted" && ctx.hasPendingMessages()) return;
		if (reason === "aborted") {
			bot.set("idle", "Stopped. Ready when you are.");
			return;
		}
		if (reason === "error" || reason === "length") {
			bot.set("error", final?.errorMessage || "The reply ended early — check the transcript");
			return;
		}
		bot.set("happy", "Done");
		bot.after("settle", SETTLE_MS, () => {
			if (bot.mood === "happy") bot.set("idle", "Ready");
		});
	});
}
