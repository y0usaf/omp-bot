import { execFile } from "node:child_process";

export type SpotlightTier = "whiskers" | "bm25" | "spill";

export type SpotlightConfig = {
	url?: string;
	model?: string;
	token?: string;
	timeoutMs?: number;
	maxBytes?: number;
	maxLines?: number;
	sessionId?: string;
	task?: string;
	said?: string;
	intent?: string;
	commands?: string[];
	fetch?: typeof fetch;
	resolveToken?: () => Promise<string | null>;
	authCmd?: string;
	now?: () => number;
};

export type ShapeOptions = {
	body: string;
	spillPath: string;
	totalBytes: number;
	source?: string;
	maxBytes?: number;
	maxLines?: number;
	config?: SpotlightConfig;
	signal?: AbortSignal;
};

export type LineIsland = {
	startLine: number;
	endLine: number;
};

export type ShapeResult = {
	text: string;
	tier: SpotlightTier;
	model?: string;
	fallbackReason?: string;
	islands?: LineIsland[];
	omittedBytes: number;
	omittedLines: number;
	inputTokens?: number;
	costUsd?: number;
	requestId?: string | null;
	ms: number;
};

export const DEFAULT_SPOTLIGHT_CLOUD_URL = "https://cloud.stencil.so/v1/spotlight";
export const DEFAULT_SPOTLIGHT_MODELS = ["whiskers-latest", "whiskers-1.0.0"] as const;
export const DEFAULT_SPOTLIGHT_PROBE = "The most important line in this output is: `";
export const DEFAULT_INTENT_PROBE = "To get {intent}, the key line is: `";
export const DEFAULT_TIMEOUT_MS = 2500;
export const DEFAULT_MAX_BYTES = 15360;
export const DEFAULT_MAX_LINES = 240;
export const MAX_SPOTLIGHT_BODY_BYTES = 32 * 1024 * 1024;
export const STENCIL_CLIENT_HEADER = "X-Stencil-Client";
export const STENCIL_SESSION_HEADER = "X-Session-ID";
export const STENCIL_CLIENT_VALUE = "omp-bot/spotlight";

const MAX_WHISKERS_ITEMS = 400;
const MAX_WHISKERS_ITEM_CHARS = 1200;
const CONTEXT_FIELD_CHARS = 2000;
const DENIED_BACKOFF_MS = 6 * 60 * 60 * 1000;
const BUSY_BACKOFF_MS = 60 * 1000;
const TOKEN_CACHE_HIT_MS = 30 * 1000;
const TOKEN_CACHE_MISS_MS = 15 * 1000;
const AUTH_TIMEOUT_MS = 1000;

const STOPWORDS = new Set([
	"echo", "cat", "ls", "cd", "pwd", "grep", "egrep", "fgrep", "rg", "find",
	"python", "python3", "node", "bun", "sh", "bash", "zsh", "env", "export",
	"sed", "awk", "head", "tail", "sort", "uniq", "wc", "tee", "cut", "tr",
	"xargs", "printf", "test", "true", "false", "null", "none", "nil",
	"const", "let", "var", "def", "function", "class", "import", "from",
	"return", "print", "console", "log", "for", "while", "if", "then", "else",
	"elif", "fi", "do", "done", "case", "esac", "in", "to", "of", "on", "at",
	"by", "is", "it", "as", "or", "an", "and", "the", "with", "this", "that",
	"not", "be", "are", "was", "were", "has", "have", "had", "will", "can",
	"stdout", "stderr", "json", "utf", "utf8", "str", "int", "list", "dict",
]);

const ERROR_RE = /\b(?:error|err!|exception|traceback|panic|fatal|failed|failure|assertionerror|typeerror|syntaxerror|referenceerror|valueerror|keyerror|runtimeerror|segfault|sigsegv|sigkill|oom|killed|enoent|eacces|eaddrinuse|econnrefused|timeout|timed out|errno|cannot\s|unable\s+to|denied|refused|conflict|corrupt)\b|^(?:FAIL|ERROR|ERR|FATAL)\b|\bFAIL:|exit(?:ed)?(?:\s+with)?\s+(?:code\s+)?[1-9]\d*/i;
const STACK_RE = /^\s*(?:at\s+\S+.*:\d+:\d+|File\s+".+",\s*line\s+\d+|#\d+\s+0x[0-9a-f]+|-->\s+\S+:\d+:\d+)/;
const DIFF_RE = /^(?:diff --git|index [0-9a-f]+\.\.|@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@|---\s|\+\+\+\s)/;
const FILE_LINE_RE = /^(?:[A-Za-z0-9_./-]+\.[A-Za-z0-9]+):(\d+)(?::\d+)?(?::|\s|$)/;
const SUMMARY_RE = /\b(?:passed|failed|skipped|errors?|total|duration|summary|warnings?|built in|exit_code|tests?\s+ran|ok\s+\d+)\b|^={3,}$|^-{3,}$/i;
const WARN_RE = /\b(?:warn|warning|deprecated)\b/i;
const HEADING_RE = /^#{1,4}\s+\S/;
const TABLE_HEADER_RE = /^(?:\s*[A-Z][A-Z0-9_ -]*\|[A-Z0-9_ -|]+|\s*[A-Z_][A-Z0-9_]{2,}(?:\s{2,}|\t+)[A-Z_][A-Z0-9_]{2,})/;

type BackoffEntry = { until: number; status: number; code: string | null };
type TokenCache = { value: string | null; until: number; key: string };

const deniedBackoff = new Map<string, BackoffEntry>();
const busyBackoff = new Map<string, BackoffEntry>();
let tokenCache: TokenCache | undefined;

export function resetSpotlightState(): void {
	deniedBackoff.clear();
	busyBackoff.clear();
	tokenCache = undefined;
}

function toOrigin(url: string): string {
	return url.replace(/\/+$/, "").replace(/\/v1$/, "");
}

function clampField(value: string | undefined): string | undefined {
	if (!value) return undefined;
	const trimmed = value.trim();
	if (!trimmed) return undefined;
	return trimmed.length > CONTEXT_FIELD_CHARS ? trimmed.slice(0, CONTEXT_FIELD_CHARS) : trimmed;
}

function utf8ByteLength(text: string): number {
	return Buffer.byteLength(text, "utf8");
}

function sliceUtf8Head(text: string, maxBytes: number): string {
	if (maxBytes <= 0) return "";
	const bytes = Buffer.from(text, "utf8");
	if (bytes.length <= maxBytes) return text;
	let end = maxBytes;
	while (end > 0 && (bytes[end] & 0xc0) === 0x80) end--;
	return bytes.subarray(0, end).toString("utf8");
}

function sliceUtf8Tail(text: string, maxBytes: number): string {
	if (maxBytes <= 0) return "";
	const bytes = Buffer.from(text, "utf8");
	if (bytes.length <= maxBytes) return text;
	let start = bytes.length - maxBytes;
	while (start < bytes.length && (bytes[start] & 0xc0) === 0x80) start++;
	return bytes.subarray(start).toString("utf8");
}

function clipLine(line: string, maxBytes: number): string {
	const bytes = Buffer.from(line, "utf8");
	if (bytes.length <= maxBytes) return line;
	const markerReserve = 40;
	if (maxBytes <= markerReserve + 16) return sliceUtf8Head(line, maxBytes);
	const headBudget = Math.floor((maxBytes - markerReserve) * 0.65);
	const tailBudget = maxBytes - markerReserve - headBudget;
	const head = sliceUtf8Head(line, headBudget);
	const tail = sliceUtf8Tail(line, tailBudget);
	const omitted = Math.max(0, bytes.length - utf8ByteLength(head) - utf8ByteLength(tail));
	const marker = `...[omitted ${omitted} bytes]...`;
	const joined = `${head}${marker}${tail}`;
	if (utf8ByteLength(joined) <= maxBytes) return joined;
	return sliceUtf8Head(line, Math.max(0, maxBytes - utf8ByteLength(marker))) + marker;
}

export function resolveSpotlightUrl(config?: SpotlightConfig): { url: string; explicit: boolean; gateway: boolean } {
	const cfgUrl = config?.url?.trim();
	if (cfgUrl) return { url: cfgUrl, explicit: true, gateway: false };
	const envUrl = process.env.OMP_SPOTLIGHT_URL?.trim();
	if (envUrl) return { url: envUrl, explicit: true, gateway: false };
	const stencilUrl = process.env.STENCIL_SPOTLIGHT_URL?.trim();
	if (stencilUrl) return { url: stencilUrl, explicit: true, gateway: false };
	const gwOrigin = process.env.OMP_AUTH_GATEWAY_URL?.trim();
	if (gwOrigin) return { url: `${toOrigin(gwOrigin)}/v1/spotlight`, explicit: true, gateway: true };
	const cloudOrigin = process.env.STENCIL_CLOUD_URL?.trim();
	if (cloudOrigin) return { url: `${toOrigin(cloudOrigin)}/v1/spotlight`, explicit: true, gateway: false };
	return { url: DEFAULT_SPOTLIGHT_CLOUD_URL, explicit: false, gateway: false };
}

function resolveModel(config?: SpotlightConfig): string {
	return config?.model?.trim() || process.env.OMP_SPOTLIGHT_MODEL?.trim() || DEFAULT_SPOTLIGHT_MODELS[0];
}

function resolveTimeoutMs(config?: SpotlightConfig): number {
	const raw = config?.timeoutMs ?? Number(process.env.OMP_SPOTLIGHT_TIMEOUT_MS);
	if (!Number.isFinite(raw) || raw <= 0) return DEFAULT_TIMEOUT_MS;
	return Math.min(30000, Math.max(50, Math.round(raw)));
}

function accountKey(url: string, token: string): string {
	const tail = token.length > 12 ? token.slice(-12) : token;
	return `${url}\n${token.length}:${tail}`;
}

function parseRetryAfterMs(headers: Headers): number | null {
	const msRaw = headers.get("retry-after-ms");
	if (msRaw !== null) {
		const ms = Number(msRaw.trim());
		if (Number.isFinite(ms) && ms > 0) return Math.round(ms);
	}
	const secRaw = headers.get("retry-after");
	if (secRaw !== null) {
		const sec = Number(secRaw.trim());
		if (Number.isFinite(sec) && sec > 0) return Math.round(sec * 1000);
		const parsedDate = Date.parse(secRaw);
		if (Number.isFinite(parsedDate)) {
			const delta = parsedDate - Date.now();
			if (delta > 0) return Math.round(delta);
		}
	}
	return null;
}

function readTokenFromAuthCmd(cmd: string): Promise<string | null> {
	return new Promise((resolve) => {
		try {
			execFile(
				cmd,
				["json", "token", "stencil"],
				{ timeout: AUTH_TIMEOUT_MS, maxBuffer: 65536, encoding: "utf8" },
				(err, stdout) => {
					if (err || !stdout) {
						resolve(null);
						return;
					}
					try {
						const parsed = JSON.parse(stdout) as Record<string, unknown>;
						const secret =
							typeof parsed.access === "string" && parsed.access.trim()
								? parsed.access.trim()
								: typeof parsed.key === "string" && parsed.key.trim()
									? parsed.key.trim()
									: null;
						resolve(secret);
					} catch {
						resolve(null);
					}
				},
			);
		} catch {
			resolve(null);
		}
	});
}

export async function resolveSpotlightToken(
	config: SpotlightConfig | undefined,
	gateway: boolean,
): Promise<string | null> {
	if (config?.token !== undefined) return config.token.trim() || null;
	if (config?.resolveToken) {
		try {
			const val = await config.resolveToken();
			return val?.trim() || null;
		} catch {
			return null;
		}
	}
	const envToken = process.env.OMP_SPOTLIGHT_TOKEN?.trim();
	if (envToken) return envToken;
	const stencilKey = process.env.STENCIL_API_KEY?.trim();
	if (stencilKey) return stencilKey;
	if (gateway) {
		const gwToken = process.env.OMP_AUTH_GATEWAY_TOKEN?.trim();
		if (gwToken) return gwToken;
	}
	const authCmd = config?.authCmd?.trim() || process.env.OMP_CREST_AUTH_BIN?.trim() || "crest-auth";
	const now = (config?.now ?? Date.now)();
	if (tokenCache && tokenCache.key === authCmd && tokenCache.until > now) return tokenCache.value;
	const value = await readTokenFromAuthCmd(authCmd);
	tokenCache = {
		value,
		until: now + (value ? TOKEN_CACHE_HIT_MS : TOKEN_CACHE_MISS_MS),
		key: authCmd,
	};
	return value;
}

export function isBinaryOrDegenerate(body: string): boolean {
	if (typeof body !== "string") return true;
	if (body.length === 0) return false;
	if (body.includes("\0")) return true;
	const sampleLen = Math.min(body.length, 8192);
	let bad = 0;
	for (let i = 0; i < sampleLen; i++) {
		const code = body.charCodeAt(i);
		if (code === 0x09 || code === 0x0a || code === 0x0d || code === 0x1b) continue;
		if (code < 0x20 || code === 0x7f || code === 0xfffd) bad++;
	}
	return bad / sampleLen > 0.15;
}

function splitWordParts(token: string): string[] {
	const parts: string[] = [];
	const lower = token.toLowerCase();
	if (lower.length >= 2) parts.push(lower);
	const split = token
		.replace(/([a-z0-9])([A-Z])/g, "$1 $2")
		.replace(/[._/:-]+/g, " ")
		.toLowerCase()
		.split(/\s+/);
	for (const part of split) {
		if (part.length >= 2 && part !== lower) parts.push(part);
	}
	return parts;
}

function tokenize(text: string): string[] {
	const out: string[] = [];
	const matches = text.match(/[A-Za-z_][A-Za-z0-9_./:-]{1,}|[0-9]{2,}/g);
	if (!matches) return out;
	for (const raw of matches) {
		for (const part of splitWordParts(raw)) {
			if (part.length >= 2 && part.length <= 48) out.push(part);
		}
	}
	return out;
}

export function extractQueryTerms(parts: Array<string | undefined>): string[] {
	const seen = new Set<string>();
	const terms: string[] = [];
	for (const part of parts) {
		if (!part) continue;
		for (const token of tokenize(part)) {
			if (STOPWORDS.has(token) || /^\d+$/.test(token)) continue;
			if (!seen.has(token)) {
				seen.add(token);
				terms.push(token);
				if (terms.length >= 64) return terms;
			}
		}
	}
	return terms;
}

export function structuralScore(line: string, index: number): number {
	if (!line.trim()) return 0;
	let score = 0;
	if (ERROR_RE.test(line)) score += 4.5;
	if (DIFF_RE.test(line)) score += 3.8;
	if (STACK_RE.test(line)) score += 3.2;
	if (SUMMARY_RE.test(line) && /\d/.test(line)) score += 2.5;
	else if (SUMMARY_RE.test(line) && /^={3,}$|^-{3,}$/.test(line.trim())) score += 0.6;
	if (FILE_LINE_RE.test(line)) score += 2.2;
	if (WARN_RE.test(line)) score += 1.6;
	if (HEADING_RE.test(line)) score += 1.4;
	if (index < 25) {
		if (TABLE_HEADER_RE.test(line)) score += 1.8;
		if (index === 0 && /^\s*[\[{]/.test(line)) score += 1.5;
	}
	return score;
}

export function scoreLinesBM25(lines: readonly string[], queryTerms: readonly string[]): number[] {
	const n = lines.length;
	const scores = new Array<number>(n).fill(0);
	if (n === 0) return scores;
	const lineFreq = new Map<string, number>();
	for (let i = 0; i < n; i++) {
		const trimmed = lines[i].trim();
		if (trimmed) lineFreq.set(trimmed, (lineFreq.get(trimmed) ?? 0) + 1);
	}
	const structScores = new Array<number>(n);
	for (let i = 0; i < n; i++) structScores[i] = structuralScore(lines[i], i);

	if (queryTerms.length > 0) {
		const qSet = new Set(queryTerms);
		const df = new Map<string, number>();
		const docLens = new Array<number>(n).fill(0);
		const docTermMaps: Array<Map<string, number> | null> = new Array(n).fill(null);
		let totalLen = 0;
		for (let i = 0; i < n; i++) {
			const toks = tokenize(lines[i]);
			docLens[i] = toks.length;
			totalLen += toks.length;
			if (toks.length === 0) continue;
			let map: Map<string, number> | null = null;
			for (const tok of toks) {
				if (!qSet.has(tok)) continue;
				if (!map) map = new Map();
				map.set(tok, (map.get(tok) ?? 0) + 1);
			}
			if (map) {
				docTermMaps[i] = map;
				for (const term of map.keys()) df.set(term, (df.get(term) ?? 0) + 1);
			}
		}
		const avgdl = totalLen > 0 ? totalLen / n : 1;
		const k1 = 1.2;
		const b = 0.75;
		const idf = new Map<string, number>();
		for (const term of qSet) {
			const count = df.get(term) ?? 0;
			if (count > 0) idf.set(term, Math.log(1 + (n - count + 0.5) / (count + 0.5)));
		}
		for (let i = 0; i < n; i++) {
			const map = docTermMaps[i];
			if (!map) continue;
			const dl = docLens[i];
			let s = 0;
			for (const [term, tf] of map) {
				const w = idf.get(term);
				if (!w) continue;
				s += w * ((tf * (k1 + 1)) / (tf + k1 * (1 - b + (b * dl) / avgdl)));
			}
			scores[i] = s;
		}
	}

	for (let i = 0; i < n; i++) {
		let combined = scores[i] + structScores[i];
		if (combined > 0) {
			const freq = lineFreq.get(lines[i].trim()) ?? 1;
			if (freq > 10) combined /= 1 + Math.log2(freq / 10);
		}
		scores[i] = combined;
	}
	return scores;
}

function mergeIslands(ranges: Array<[number, number]>, mergeGap: number): Array<[number, number]> {
	if (ranges.length === 0) return [];
	const sorted = [...ranges].sort((a, b) => a[0] - b[0] || a[1] - b[1]);
	const out: Array<[number, number]> = [sorted[0]];
	for (let i = 1; i < sorted.length; i++) {
		const prev = out[out.length - 1];
		const cur = sorted[i];
		if (cur[0] <= prev[1] + mergeGap + 1) {
			if (cur[1] > prev[1]) prev[1] = cur[1];
		} else {
			out.push([cur[0], cur[1]]);
		}
	}
	return out;
}

function expandLineRanges(selected: Set<number>, n: number, mergeGap: number): Array<[number, number]> {
	const ranges: Array<[number, number]> = [];
	const sorted = [...selected].sort((a, b) => a - b);
	for (const idx of sorted) {
		if (idx < 0 || idx >= n) continue;
		ranges.push([idx, idx]);
	}
	return mergeIslands(ranges, mergeGap);
}

function renderIslands(
	lines: readonly string[],
	islands: Array<[number, number]>,
	tier: SpotlightTier,
	totalBytes: number,
	spillPath: string,
	maxBytes: number,
	maxLines: number,
): { text: string; keptIslands: LineIsland[]; omittedBytes: number; omittedLines: number } {
	const n = lines.length;
	const footer = `[spotlight:${tier} full=${totalBytes}B lines=${n} spill=${spillPath}]`;
	const footerBytes = utf8ByteLength(footer);
	if (maxBytes <= footerBytes + 4) {
		const safe = sliceUtf8Head(footer, maxBytes);
		return { text: safe, keptIslands: [], omittedBytes: totalBytes, omittedLines: n };
	}

	const kept = new Uint8Array(n);
	for (const [s, e] of islands) {
		for (let i = Math.max(0, s); i <= Math.min(n - 1, e); i++) kept[i] = 1;
	}

	const lineBytes = lines.map((l) => utf8ByteLength(l));
	const bodyBudget = maxBytes - footerBytes - 1;
	const bodyLineBudget = Math.max(1, maxLines - 1);
	const singleLineCap = n === 1 ? Math.max(200, bodyBudget - 64) : Math.max(200, Math.floor(bodyBudget * 0.4));

	const parts: string[] = [];
	const keptIslands: LineIsland[] = [];
	let usedBytes = 0;
	let usedLines = 0;
	let shownLineCount = 0;
	let cursor = 0;

	const append = (chunk: string, lineCount: number): boolean => {
		const need = utf8ByteLength(chunk) + (parts.length > 0 ? 1 : 0);
		if (usedBytes + need > bodyBudget || usedLines + lineCount > bodyLineBudget) return false;
		parts.push(chunk);
		usedBytes += need;
		usedLines += lineCount;
		return true;
	};

	const gapLine = (startIdx: number, endIdx: number): string => {
		let omittedB = 0;
		for (let i = startIdx; i <= endIdx; i++) omittedB += lineBytes[i] + 1;
		const count = endIdx - startIdx + 1;
		return `...[omitted ${count} lines / ${omittedB} bytes]...`;
	};

	for (const [start, end] of islands) {
		if (start > cursor) {
			if (!append(gapLine(cursor, start - 1), 1)) break;
		}
		const header = `--- L${start + 1}-L${end + 1} ---`;
		const headerCost = utf8ByteLength(header) + (parts.length > 0 ? 1 : 0);
		if (usedBytes + headerCost > bodyBudget || usedLines + 1 >= bodyLineBudget) break;
		let islandStart = -1;
		let islandEnd = -1;
		const islandLines: string[] = [];
		let islandBytes = 0;
		for (let i = start; i <= end; i++) {
			const remainingBytes = bodyBudget - usedBytes - headerCost - islandBytes - (islandLines.length > 0 ? 1 : 0);
			const remainingLines = bodyLineBudget - usedLines - 1 - islandLines.length;
			if (remainingLines <= 0 || remainingBytes <= 16) break;
			const rawLine = lines[i];
			const capped =
				utf8ByteLength(rawLine) > Math.min(singleLineCap, remainingBytes)
					? clipLine(rawLine, Math.min(singleLineCap, remainingBytes))
					: rawLine;
			const cBytes = utf8ByteLength(capped);
			if (cBytes > remainingBytes) break;
			if (islandLines.length > 0) islandBytes += 1;
			islandBytes += cBytes;
			islandLines.push(capped);
			if (islandStart < 0) islandStart = i;
			islandEnd = i;
		}
		if (islandLines.length === 0) break;
		if (!append(header, 1)) break;
		for (const line of islandLines) {
			append(line, 1);
			shownLineCount++;
		}
		keptIslands.push({ startLine: islandStart + 1, endLine: islandEnd + 1 });
		cursor = islandEnd + 1;
		if (islandEnd < end) break;
	}

	if (cursor < n) {
		const tailGap = gapLine(cursor, n - 1);
		if (!append(tailGap, 1)) {
			const shortGap = `...[omitted ${n - cursor} lines]...`;
			if (utf8ByteLength(shortGap) + 1 <= bodyBudget - usedBytes && usedLines + 1 <= bodyLineBudget) {
				append(shortGap, 1);
			}
		}
	}

	if (parts.length === 0) {
		const fallbackClip = clipLine(lines[0] ?? "", Math.max(0, bodyBudget));
		parts.push(fallbackClip);
	}

	let text = `${parts.join("\n")}\n${footer}`;
	if (utf8ByteLength(text) > maxBytes) {
		text = `${sliceUtf8Head(parts.join("\n"), Math.max(0, maxBytes - footerBytes - 1))}\n${footer}`;
	}
	const omittedLines = Math.max(0, n - shownLineCount);
	const omittedBytes = Math.max(0, totalBytes - utf8ByteLength(text));
	return { text, keptIslands, omittedBytes, omittedLines };
}

function buildSelectedIslands(
	lines: readonly string[],
	scores: readonly number[],
	maxBytes: number,
	maxLines: number,
): Array<[number, number]> {
	const n = lines.length;
	if (n === 0) return [];
	const lineBytes = lines.map((l) => utf8ByteLength(l) + 1);
	const budgetBytes = Math.max(256, maxBytes - 512);
	const budgetLines = Math.max(8, maxLines - 8);
	const selected = new Set<number>();
	let estBytes = 0;

	const tryAdd = (idx: number, limitBytes: number, limitLines: number): boolean => {
		if (idx < 0 || idx >= n) return false;
		if (selected.has(idx)) return true;
		const cost = Math.min(lineBytes[idx], Math.floor(budgetBytes * 0.4));
		if (estBytes + cost > limitBytes || selected.size + 1 > limitLines) return false;
		selected.add(idx);
		estBytes += cost;
		return true;
	};

	const headBudget = Math.floor(budgetBytes * 0.18);
	const headLineCap = Math.max(3, Math.floor(budgetLines * 0.15));
	for (let i = 0; i < n && i < headLineCap; i++) {
		if (!tryAdd(i, headBudget, headLineCap)) break;
	}

	const tailBudget = estBytes + Math.floor(budgetBytes * 0.18);
	const tailLineCap = selected.size + Math.max(3, Math.floor(budgetLines * 0.15));
	const tailCount = Math.min(n, Math.max(3, Math.floor(budgetLines * 0.15)));
	for (let i = n - 1; i >= Math.max(0, n - tailCount); i--) {
		if (!tryAdd(i, tailBudget, tailLineCap)) break;
	}

	const ranked: Array<{ idx: number; score: number }> = [];
	for (let i = 0; i < n; i++) {
		if (scores[i] > 0) ranked.push({ idx: i, score: scores[i] });
	}
	ranked.sort((a, b) => b.score - a.score || a.idx - b.idx);

	const midReserve = Math.floor(budgetBytes * 0.78);
	const midLineCap = Math.max(selected.size, Math.floor(budgetLines * 0.85));
	for (let r = 0; r < ranked.length; r++) {
		const { idx } = ranked[r];
		const radius = r < 8 ? 2 : 1;
		tryAdd(idx, midReserve, midLineCap);
		for (let d = 1; d <= radius; d++) {
			tryAdd(idx - d, midReserve, midLineCap);
			tryAdd(idx + d, midReserve, midLineCap);
		}
		if (estBytes >= midReserve || selected.size >= midLineCap) break;
	}

	if (ranked.length === 0) {
		const extraHeadLimit = Math.floor(budgetBytes * 0.65);
		const extraHeadLines = Math.floor(budgetLines * 0.6);
		for (let i = 0; i < n; i++) {
			if (!selected.has(i) && !tryAdd(i, extraHeadLimit, extraHeadLines)) break;
		}
		for (let i = n - 1; i >= 0; i--) {
			if (!selected.has(i) && !tryAdd(i, midReserve, midLineCap)) break;
		}
	}

	return expandLineRanges(selected, n, 2);
}

export function shapeWithScores(
	lines: readonly string[],
	scores: readonly number[],
	tier: SpotlightTier,
	totalBytes: number,
	spillPath: string,
	maxBytes: number,
	maxLines: number,
): Omit<ShapeResult, "ms" | "model" | "fallbackReason" | "inputTokens" | "costUsd" | "requestId"> & {
	tier: SpotlightTier;
} {
	const islands = buildSelectedIslands(lines, scores, maxBytes, maxLines);
	const rendered = renderIslands(lines, islands, tier, totalBytes, spillPath, maxBytes, maxLines);
	return {
		text: rendered.text,
		tier,
		islands: rendered.keptIslands,
		omittedBytes: rendered.omittedBytes,
		omittedLines: rendered.omittedLines,
	};
}

export function shapeBM25(options: ShapeOptions): ShapeResult {
	const started = performance.now();
	const maxBytes = Math.max(128, options.maxBytes ?? options.config?.maxBytes ?? DEFAULT_MAX_BYTES);
	const maxLines = Math.max(8, options.maxLines ?? options.config?.maxLines ?? DEFAULT_MAX_LINES);
	const lines = options.body.split("\n");
	const queryTerms = extractQueryTerms([
		options.source,
		options.config?.task,
		options.config?.said,
		options.config?.intent,
	]);
	const scores = scoreLinesBM25(lines, queryTerms);
	const shaped = shapeWithScores(lines, scores, "bm25", options.totalBytes, options.spillPath, maxBytes, maxLines);
	return { ...shaped, ms: Math.max(0, Math.round(performance.now() - started)) };
}

export function shapePlainSpill(options: ShapeOptions, fallbackReason?: string): ShapeResult {
	const started = performance.now();
	const maxBytes = Math.max(128, options.maxBytes ?? options.config?.maxBytes ?? DEFAULT_MAX_BYTES);
	const body = typeof options.body === "string" ? options.body : "";
	const bytes = Buffer.from(body, "utf8");
	const footer = `[spotlight:spill full=${options.totalBytes}B spill=${options.spillPath}]`;
	const footerBytes = utf8ByteLength(footer);
	const lineCount = body ? body.split("\n").length : 0;
	if (maxBytes <= footerBytes + 48) {
		return {
			text: sliceUtf8Head(footer, maxBytes),
			tier: "spill",
			fallbackReason,
			omittedBytes: options.totalBytes,
			omittedLines: lineCount,
			ms: Math.max(0, Math.round(performance.now() - started)),
		};
	}
	const bodyBudget = maxBytes - footerBytes - 1;
	const markerReserve = 48;
	const headBudget = Math.max(0, Math.floor((bodyBudget - markerReserve) * 0.65));
	const tailBudget = Math.max(0, bodyBudget - markerReserve - headBudget);
	const head = sliceUtf8Head(body, headBudget);
	const tail = sliceUtf8Tail(body, tailBudget);
	const headLen = utf8ByteLength(head);
	const tailLen = utf8ByteLength(tail);
	const omitted = Math.max(0, bytes.length - headLen - tailLen);
	let finalHead = head;
	let finalOmitted = omitted;
	let text = `${finalHead}\n...[omitted ${finalOmitted} bytes]...\n${tail}\n${footer}`;
	if (utf8ByteLength(text) > maxBytes) {
		const shrink = utf8ByteLength(text) - maxBytes + 8;
		finalHead = sliceUtf8Head(body, Math.max(0, headBudget - shrink));
		finalOmitted = Math.max(0, bytes.length - utf8ByteLength(finalHead) - tailLen);
		text = `${finalHead}\n...[omitted ${finalOmitted} bytes]...\n${tail}\n${footer}`;
	}
	return {
		text,
		tier: "spill",
		fallbackReason,
		omittedBytes: finalOmitted,
		omittedLines: Math.max(0, lineCount - (finalHead.split("\n").length + tail.split("\n").length)),
		ms: Math.max(0, Math.round(performance.now() - started)),
	};
}

function groupLinesForWhiskers(lines: readonly string[]): {
	items: string[];
	ranges: Array<[number, number]>;
} {
	const n = lines.length;
	if (n === 0) return { items: [], ranges: [] };
	const groupSize = Math.max(1, Math.ceil(n / MAX_WHISKERS_ITEMS));
	const items: string[] = [];
	const ranges: Array<[number, number]> = [];
	for (let start = 0; start < n; start += groupSize) {
		const end = Math.min(n - 1, start + groupSize - 1);
		let chunk = lines.slice(start, end + 1).join("\n");
		if (chunk.length > MAX_WHISKERS_ITEM_CHARS) chunk = chunk.slice(0, MAX_WHISKERS_ITEM_CHARS);
		items.push(chunk);
		ranges.push([start, end]);
	}
	return { items, ranges };
}

function parseWhiskersReply(
	text: string,
	expectedItems: number,
): { scores: number[]; inputTokens: number } | null {
	let parsed: { answers?: Record<string, { scores?: unknown }>; usage?: { input_tokens?: unknown } };
	try {
		parsed = JSON.parse(text);
	} catch {
		return null;
	}
	const rawScores = parsed?.answers?.keep?.scores;
	if (
		!Array.isArray(rawScores) ||
		rawScores.length !== expectedItems ||
		!rawScores.every((v) => typeof v === "number" && Number.isFinite(v))
	) {
		return null;
	}
	const inputTokens = typeof parsed?.usage?.input_tokens === "number" ? parsed.usage.input_tokens : 0;
	return { scores: rawScores as number[], inputTokens };
}

async function tryWhiskers(options: ShapeOptions): Promise<{ result?: ShapeResult; reason: string }> {
	if (process.env.OMP_SPOTLIGHT_DISABLED === "1") return { reason: "disabled" };
	if (options.signal?.aborted) return { reason: "aborted" };
	const config = options.config;
	const nowFn = config?.now ?? Date.now;
	const now = nowFn();
	const { url, explicit, gateway } = resolveSpotlightUrl(config);
	const model = resolveModel(config);
	const timeoutMs = resolveTimeoutMs(config);
	const token = await resolveSpotlightToken(config, gateway);
	if (!token && !explicit) return { reason: "no_credential" };

	const key = accountKey(url, token ?? "");
	const denied = deniedBackoff.get(key);
	if (denied && denied.until > now) return { reason: `denied_${denied.status}${denied.code ? `_${denied.code}` : ""}` };
	const busy = busyBackoff.get(url);
	if (busy && busy.until > now) return { reason: `busy_${busy.status}` };

	const lines = options.body.split("\n");
	const { items, ranges } = groupLinesForWhiskers(lines);
	if (items.length === 0) return { reason: "empty" };

	const intent = clampField(config?.intent);
	const probe = intent ? DEFAULT_INTENT_PROBE.replace("{intent}", intent) : DEFAULT_SPOTLIGHT_PROBE;
	const state: Record<string, unknown> = {};
	const task = clampField(config?.task);
	const said = clampField(config?.said);
	if (task) state.task = task;
	if (said) state.said = said;
	if (intent) state.intent = intent;
	if (Array.isArray(config?.commands) && config.commands.length > 0) {
		state.commands = config.commands.slice(-3).map((c) => clampField(c) ?? "").filter(Boolean);
	}

	const payload = JSON.stringify({
		model,
		state,
		source: clampField(options.source) ?? "bash",
		items,
		questions: { keep: { probe } },
		thinking: "low",
	});
	if (utf8ByteLength(payload) > MAX_SPOTLIGHT_BODY_BYTES) return { reason: "payload_too_large" };

	const headers: Record<string, string> = {
		"content-type": "application/json",
		"user-agent": "omp-bot",
		[STENCIL_CLIENT_HEADER]: STENCIL_CLIENT_VALUE,
	};
	if (token) headers.authorization = `Bearer ${token}`;
	const sessionId = config?.sessionId?.trim();
	if (sessionId) headers[STENCIL_SESSION_HEADER] = sessionId;

	const fetchFn = config?.fetch ?? globalThis.fetch;
	if (typeof fetchFn !== "function") return { reason: "no_fetch" };

	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(new Error("timeout")), timeoutMs);
	const onCallerAbort = () => controller.abort(options.signal?.reason);
	if (options.signal) options.signal.addEventListener("abort", onCallerAbort, { once: true });

	const started = performance.now();
	let response: Response;
	let replyText = "";
	try {
		response = await fetchFn(url, {
			method: "POST",
			headers,
			body: payload,
			signal: controller.signal,
		});
		replyText = await response.text();
	} catch {
		const timedOut = controller.signal.aborted && !options.signal?.aborted;
		return { reason: timedOut ? "timeout" : options.signal?.aborted ? "aborted" : "transport" };
	} finally {
		clearTimeout(timer);
		if (options.signal) options.signal.removeEventListener("abort", onCallerAbort);
	}

	const ms = Math.max(0, Math.round(performance.now() - started));
	if (response.status !== 200) {
		let code: string | null = null;
		try {
			const parsed = JSON.parse(replyText) as { error?: unknown };
			if (typeof parsed?.error === "string") code = parsed.error;
		} catch {}
		if (response.status === 401) tokenCache = undefined;
		if (response.status === 402 || (response.status === 403 && (code === "waitlisted" || code === "forbidden"))) {
			deniedBackoff.set(key, { until: nowFn() + DENIED_BACKOFF_MS, status: response.status, code });
		} else if (response.status === 429 || response.status === 503) {
			const wait = Math.min(parseRetryAfterMs(response.headers) ?? BUSY_BACKOFF_MS, DENIED_BACKOFF_MS);
			busyBackoff.set(url, { until: nowFn() + wait, status: response.status, code });
		}
		return { reason: `http_${response.status}${code ? `_${code}` : ""}` };
	}

	const parsed = parseWhiskersReply(replyText, items.length);
	if (!parsed) return { reason: "bad_reply" };

	const lineScores = new Array<number>(lines.length).fill(0);
	const sortedW = [...parsed.scores].sort((a, b) => a - b);
	const medianW = sortedW.length > 0 ? sortedW[Math.floor(sortedW.length / 2)] : 0;
	const maxW = sortedW.length > 0 ? sortedW[sortedW.length - 1] : 0;
	const minKeepW = maxW > medianW ? Math.max(0.15, medianW + (maxW - medianW) * 0.2) : 0.15;
	for (let i = 0; i < ranges.length; i++) {
		const [start, end] = ranges[i];
		const wScore = Math.max(0, parsed.scores[i]);
		const boost = wScore >= minKeepW ? wScore * 10 : 0;
		for (let idx = start; idx <= end; idx++) {
			lineScores[idx] = boost + structuralScore(lines[idx], idx) * 0.15;
		}
	}

	const maxBytes = Math.max(128, options.maxBytes ?? config?.maxBytes ?? DEFAULT_MAX_BYTES);
	const maxLines = Math.max(8, options.maxLines ?? config?.maxLines ?? DEFAULT_MAX_LINES);
	const shaped = shapeWithScores(lines, lineScores, "whiskers", options.totalBytes, options.spillPath, maxBytes, maxLines);
	const costRaw = Number(response.headers.get("stencil-cost-usd") ?? 0);
	return {
		reason: "ok",
		result: {
			...shaped,
			model,
			inputTokens: parsed.inputTokens,
			costUsd: Number.isFinite(costRaw) ? costRaw : 0,
			requestId: response.headers.get("x-request-id"),
			ms,
		},
	};
}

export async function shapeOutput(options: ShapeOptions): Promise<ShapeResult> {
	try {
		if (isBinaryOrDegenerate(options.body)) {
			return shapePlainSpill(options, "binary_or_degenerate");
		}
		let fallbackReason = "unknown";
		try {
			const attempt = await tryWhiskers(options);
			if (attempt.result) return attempt.result;
			fallbackReason = attempt.reason;
		} catch (error) {
			fallbackReason = `whiskers_error:${error instanceof Error ? error.message : String(error)}`;
		}
		const bm25Result = shapeBM25(options);
		return { ...bm25Result, fallbackReason };
	} catch (error) {
		return shapePlainSpill(options, `floor_error:${error instanceof Error ? error.message : String(error)}`);
	}
}
