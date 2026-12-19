import { afterEach, beforeEach, describe, expect, it } from "bun:test";
import {
	DEFAULT_SPOTLIGHT_CLOUD_URL,
	DEFAULT_SPOTLIGHT_MODELS,
	DEFAULT_SPOTLIGHT_PROBE,
	STENCIL_CLIENT_HEADER,
	STENCIL_SESSION_HEADER,
	extractQueryTerms,
	isBinaryOrDegenerate,
	resetSpotlightState,
	resolveSpotlightToken,
	resolveSpotlightUrl,
	scoreLinesBM25,
	shapeBM25,
	shapeOutput,
	shapePlainSpill,
} from "../omp/spotlight.ts";

const ENV_KEYS = [
	"OMP_SPOTLIGHT_URL",
	"OMP_SPOTLIGHT_TOKEN",
	"OMP_SPOTLIGHT_MODEL",
	"OMP_SPOTLIGHT_TIMEOUT_MS",
	"OMP_SPOTLIGHT_DISABLED",
	"OMP_AUTH_GATEWAY_URL",
	"OMP_AUTH_GATEWAY_TOKEN",
	"STENCIL_SPOTLIGHT_URL",
	"STENCIL_CLOUD_URL",
	"STENCIL_API_KEY",
	"OMP_CREST_AUTH_BIN",
] as const;

let savedEnv: Record<string, string | undefined> = {};

beforeEach(() => {
	resetSpotlightState();
	savedEnv = {};
	for (const k of ENV_KEYS) {
		savedEnv[k] = process.env[k];
		delete process.env[k];
	}
});

afterEach(() => {
	resetSpotlightState();
	for (const k of ENV_KEYS) {
		if (savedEnv[k] === undefined) delete process.env[k];
		else process.env[k] = savedEnv[k];
	}
});

function makeNoiseLog(totalLines: number, inject: Record<number, string>): string {
	const lines: string[] = [];
	for (let i = 1; i <= totalLines; i++) {
		if (Object.hasOwn(inject, i)) lines.push(inject[i]);
		else lines.push(`line ${i} routine worker tick status=idle queue=0`);
	}
	return lines.join("\n");
}

describe("spotlight config resolution", () => {
	it("resolves URL priority order", () => {
		expect(resolveSpotlightUrl()).toEqual({ url: DEFAULT_SPOTLIGHT_CLOUD_URL, explicit: false, gateway: false });
		process.env.STENCIL_CLOUD_URL = "https://staging.stencil.so/v1/";
		expect(resolveSpotlightUrl()).toEqual({ url: "https://staging.stencil.so/v1/spotlight", explicit: true, gateway: false });
		process.env.OMP_AUTH_GATEWAY_URL = "http://127.0.0.1:43123/";
		expect(resolveSpotlightUrl()).toEqual({ url: "http://127.0.0.1:43123/v1/spotlight", explicit: true, gateway: true });
		process.env.STENCIL_SPOTLIGHT_URL = "https://custom.example/spot";
		expect(resolveSpotlightUrl()).toEqual({ url: "https://custom.example/spot", explicit: true, gateway: false });
		process.env.OMP_SPOTLIGHT_URL = "http://127.0.0.1:9999/v1/spotlight";
		expect(resolveSpotlightUrl()).toEqual({ url: "http://127.0.0.1:9999/v1/spotlight", explicit: true, gateway: false });
		expect(resolveSpotlightUrl({ url: "http://override/v1/spotlight" })).toEqual({ url: "http://override/v1/spotlight", explicit: true, gateway: false });
	});

	it("resolves tokens from env and custom resolver", async () => {
		process.env.OMP_AUTH_GATEWAY_TOKEN = "gw-secret";
		expect(await resolveSpotlightToken(undefined, true)).toBe("gw-secret");
		process.env.STENCIL_API_KEY = "sk-omp-test";
		expect(await resolveSpotlightToken(undefined, true)).toBe("sk-omp-test");
		process.env.OMP_SPOTLIGHT_TOKEN = "spot-override";
		expect(await resolveSpotlightToken(undefined, false)).toBe("spot-override");
		expect(await resolveSpotlightToken({ token: "direct" }, false)).toBe("direct");
		expect(await resolveSpotlightToken({ resolveToken: async () => "async-tok" }, false)).toBe("async-tok");
	});
});

describe("tier 1 whiskers /v1/spotlight", () => {
	it("uses whiskers reply and matches upstream v19.8.2 wire contract", async () => {
		const body = makeNoiseLog(220, {
			1: "HEADER_START run=42",
			137: "UNIQUE_NEEDLE_ALPHA value=999",
			220: "FOOTER_END ok=true",
		});
		const totalBytes = Buffer.byteLength(body, "utf8");
		let seenUrl = "";
		let seenMethod = "";
		let seenHeaders: Headers | undefined;
		let seenPayload: any;

		const server = Bun.serve({
			port: 0,
			async fetch(req) {
				seenUrl = req.url;
				seenMethod = req.method;
				seenHeaders = req.headers;
				seenPayload = await req.json();
				const scores = seenPayload.items.map((item: string) => (item.includes("UNIQUE_NEEDLE_ALPHA") ? 0.99 : 0.01));
				return Response.json(
					{ answers: { keep: { scores } }, usage: { input_tokens: 321 } },
					{ headers: { "stencil-cost-usd": "0.0012", "x-request-id": "req-abc" } },
				);
			},
		});

		try {
			const res = await shapeOutput({
				body,
				spillPath: "/tmp/test-spill.out",
				totalBytes,
				source: "run-job --check",
				maxBytes: 2400,
				maxLines: 60,
				config: {
					url: `http://127.0.0.1:${server.port}/v1/spotlight`,
					token: "stencil-tok-123",
					sessionId: "sess-42",
					task: "find the needle",
					commands: ["ls", "cat log"],
				},
			});

			expect(seenUrl).toBe(`http://127.0.0.1:${server.port}/v1/spotlight`);
			expect(seenMethod).toBe("POST");
			expect(seenHeaders?.get("authorization")).toBe("Bearer stencil-tok-123");
			expect(seenHeaders?.get("content-type")).toBe("application/json");
			expect(seenHeaders?.get(STENCIL_CLIENT_HEADER)).toBe("omp-bot/spotlight");
			expect(seenHeaders?.get(STENCIL_SESSION_HEADER)).toBe("sess-42");
			expect(seenPayload.model).toBe(DEFAULT_SPOTLIGHT_MODELS[0]);
			expect(seenPayload.source).toBe("run-job --check");
			expect(seenPayload.state).toEqual({ task: "find the needle", commands: ["ls", "cat log"] });
			expect(seenPayload.questions).toEqual({ keep: { probe: DEFAULT_SPOTLIGHT_PROBE } });
			expect(seenPayload.thinking).toBe("low");

			expect(res.tier).toBe("whiskers");
			expect(res.model).toBe(DEFAULT_SPOTLIGHT_MODELS[0]);
			expect(res.inputTokens).toBe(321);
			expect(res.costUsd).toBeCloseTo(0.0012, 6);
			expect(res.requestId).toBe("req-abc");
			expect(res.text).toContain("UNIQUE_NEEDLE_ALPHA");
			expect(res.text).toContain("HEADER_START");
			expect(res.text).toContain("FOOTER_END");
			expect(res.text).toContain("/tmp/test-spill.out");
			expect(res.text).toContain("...[omitted ");
			expect(Buffer.byteLength(res.text, "utf8")).toBeLessThanOrEqual(2400);
		} finally {
			server.stop(true);
		}
	});

	it("groups large outputs over 400 lines into <=400 items for whiskers", async () => {
		const body = makeNoiseLog(1000, { 777: "TARGET_GROUPED_HIT=1" });
		let itemCount = 0;
		const server = Bun.serve({
			port: 0,
			async fetch(req) {
				const payload = (await req.json()) as { items: string[] };
				itemCount = payload.items.length;
				const scores = payload.items.map((item) => (item.includes("TARGET_GROUPED_HIT") ? 1 : 0));
				return Response.json({ answers: { keep: { scores } }, usage: { input_tokens: 55 } });
			},
		});
		try {
			const res = await shapeOutput({
				body,
				spillPath: "/tmp/big.out",
				totalBytes: Buffer.byteLength(body, "utf8"),
				source: "big-cmd",
				maxBytes: 2500,
				maxLines: 60,
				config: { url: `http://127.0.0.1:${server.port}/v1/spotlight`, token: "tok" },
			});
			expect(itemCount).toBeLessThanOrEqual(400);
			expect(itemCount).toBeGreaterThan(1);
			expect(res.tier).toBe("whiskers");
			expect(res.text).toContain("TARGET_GROUPED_HIT=1");
			expect(Buffer.byteLength(res.text, "utf8")).toBeLessThanOrEqual(2500);
		} finally {
			server.stop(true);
		}
	});

	it("skips network call immediately when default cloud has no credential", async () => {
		let called = false;
		const body = makeNoiseLog(180, { 90: "ERROR: db connection refused" });
		const res = await shapeOutput({
			body,
			spillPath: "/tmp/nocred.out",
			totalBytes: Buffer.byteLength(body, "utf8"),
			source: "migrate",
			maxBytes: 2000,
			config: {
				authCmd: "/nonexistent/crest-auth-bin",
				fetch: async () => {
					called = true;
					throw new Error("should not be called");
				},
			},
		});
		expect(called).toBe(false);
		expect(res.tier).toBe("bm25");
		expect(res.fallbackReason).toBe("no_credential");
		expect(res.text).toContain("ERROR: db connection refused");
		expect(res.text).toContain("/tmp/nocred.out");
	});
});

describe("tier 2 fallback from whiskers errors", () => {
	const cases = [
		{ name: "401 unauthorized", status: 401, payload: { error: "unauthorized", message: "bad token" }, expected: "http_401_unauthorized" },
		{ name: "500 internal error", status: 500, payload: { error: "internal", message: "boom" }, expected: "http_500_internal" },
		{ name: "403 waitlisted", status: 403, payload: { error: "waitlisted", message: "invite only" }, expected: "http_403_waitlisted" },
		{ name: "429 rate limited", status: 429, payload: { error: "rate_limited", message: "slow down" }, expected: "http_429_rate_limited" },
	];

	for (const tc of cases) {
		it(`falls back cleanly to bm25 on HTTP ${tc.name}`, async () => {
			let hits = 0;
			const server = Bun.serve({
				port: 0,
				fetch() {
					hits++;
					return Response.json(tc.payload, {
						status: tc.status,
						headers: tc.status === 429 ? { "retry-after": "30" } : undefined,
					});
				},
			});
			try {
				const body = makeNoiseLog(200, { 125: "TypeError: cannot read property 'id' of undefined" });
				const opts = {
					body,
					spillPath: "/tmp/err.out",
					totalBytes: Buffer.byteLength(body, "utf8"),
					source: "bun test",
					maxBytes: 2200,
					config: { url: `http://127.0.0.1:${server.port}/v1/spotlight`, token: "tok-err" },
				};
				const res = await shapeOutput(opts);
				expect(res.tier).toBe("bm25");
				expect(res.fallbackReason).toBe(tc.expected);
				expect(res.text).toContain("TypeError: cannot read property");
				expect(res.text).toContain("/tmp/err.out");
				expect(Buffer.byteLength(res.text, "utf8")).toBeLessThanOrEqual(2200);

				if (tc.status === 403 || tc.status === 429) {
					const second = await shapeOutput(opts);
					expect(second.tier).toBe("bm25");
					expect(hits).toBe(1);
					expect(second.fallbackReason?.startsWith(tc.status === 403 ? "denied_403" : "busy_429")).toBe(true);
				}
			} finally {
				server.stop(true);
			}
		});
	}

	it("falls back cleanly to bm25 on timeout", async () => {
		const server = Bun.serve({
			port: 0,
			async fetch() {
				await Bun.sleep(400);
				return Response.json({ answers: { keep: { scores: [] } } });
			},
		});
		try {
			const body = makeNoiseLog(180, { 111: "FATAL: timeout reached during flush" });
			const res = await shapeOutput({
				body,
				spillPath: "/tmp/timeout.out",
				totalBytes: Buffer.byteLength(body, "utf8"),
				source: "flush",
				maxBytes: 2000,
				config: {
					url: `http://127.0.0.1:${server.port}/v1/spotlight`,
					token: "tok",
					timeoutMs: 80,
				},
			});
			expect(res.tier).toBe("bm25");
			expect(res.fallbackReason).toBe("timeout");
			expect(res.text).toContain("FATAL: timeout reached during flush");
		} finally {
			server.stop(true);
		}
	});

	it("falls back cleanly to bm25 when unreachable or bad reply", async () => {
		const body = makeNoiseLog(180, { 88: "FAIL: widget assertion mismatch" });
		const unreachable = await shapeOutput({
			body,
			spillPath: "/tmp/unreach.out",
			totalBytes: Buffer.byteLength(body, "utf8"),
			source: "check widget",
			maxBytes: 2000,
			config: { url: "http://127.0.0.1:1/v1/spotlight", token: "tok", timeoutMs: 300 },
		});
		expect(unreachable.tier).toBe("bm25");
		expect(unreachable.fallbackReason).toBe("transport");
		expect(unreachable.text).toContain("FAIL: widget assertion mismatch");

		const badServer = Bun.serve({
			port: 0,
			fetch() {
				return Response.json({ answers: { keep: { scores: [0.5] } } });
			},
		});
		try {
			const bad = await shapeOutput({
				body,
				spillPath: "/tmp/bad.out",
				totalBytes: Buffer.byteLength(body, "utf8"),
				source: "check widget",
				maxBytes: 2000,
				config: { url: `http://127.0.0.1:${badServer.port}/v1/spotlight`, token: "tok" },
			});
			expect(bad.tier).toBe("bm25");
			expect(bad.fallbackReason).toBe("bad_reply");
			expect(bad.text).toContain("FAIL: widget assertion mismatch");
		} finally {
			badServer.stop(true);
		}
	});
});

describe("tier 2 deterministic BM25 + structural island shaper", () => {
	it("extracts query terms, preserves line anchors, diffs, errors, stack frames, and bookends", () => {
		const body = makeNoiseLog(400, {
			1: "ID | NAME | STATUS",
			145: "diff --git a/src/cache_loader.ts b/src/cache_loader.ts",
			146: "@@ -10,4 +10,4 @@",
			147: "src/cache_loader.ts:12:5: ERROR CacheLoaderKey missing",
			148: "    at loadCacheEntry (src/cache_loader.ts:12:5)",
			305: "custom_token_omega resolved here",
			400: "Tests: 1 failed, 19 passed, 20 total",
		});
		const totalBytes = Buffer.byteLength(body, "utf8");
		const terms = extractQueryTerms(["inspect cacheLoaderKey custom_token_omega"]);
		expect(terms).toContain("cache");
		expect(terms).toContain("loader");
		expect(terms).toContain("custom_token_omega");

		const r1 = shapeBM25({ body, spillPath: "/tmp/bm25.out", totalBytes, source: "inspect custom_token_omega", maxBytes: 2400, maxLines: 55 });
		const r2 = shapeBM25({ body, spillPath: "/tmp/bm25.out", totalBytes, source: "inspect custom_token_omega", maxBytes: 2400, maxLines: 55 });
		expect(r1.text).toBe(r2.text);
		expect(r1.islands).toEqual(r2.islands);
		expect(r1.tier).toBe("bm25");
		expect(r1.text).toContain("ID | NAME | STATUS");
		expect(r1.text).toContain("diff --git a/src/cache_loader.ts");
		expect(r1.text).toContain("ERROR CacheLoaderKey missing");
		expect(r1.text).toContain("at loadCacheEntry");
		expect(r1.text).toContain("custom_token_omega resolved here");
		expect(r1.text).toContain("Tests: 1 failed, 19 passed, 20 total");
		expect(r1.text).toMatch(/--- L\d+-L\d+ ---/);
		expect(r1.text).toContain("...[omitted ");
		expect(r1.text).toContain("/tmp/bm25.out");
		expect(Buffer.byteLength(r1.text, "utf8")).toBeLessThanOrEqual(2400);
	});

	it("ranks rare query terms higher than repeated boilerplate", () => {
		const lines = [
			...Array.from({ length: 40 }, () => "status ok steady worker"),
			"rare_quasar_marker encountered in module",
			"normal log entry",
		];
		const scores = scoreLinesBM25(lines, ["rare_quasar_marker", "status"]);
		expect(scores[40]).toBeGreaterThan(scores[0] * 3);
	});

	it("enforces strict byte budget on giant single-line output", () => {
		const body = "Z".repeat(40000);
		const res = shapeBM25({
			body,
			spillPath: "/tmp/huge-line.out",
			totalBytes: 40000,
			source: "dump",
			maxBytes: 1200,
			maxLines: 30,
		});
		expect(res.tier).toBe("bm25");
		expect(res.text).toContain("/tmp/huge-line.out");
		expect(res.text).toContain("...[omitted ");
		expect(Buffer.byteLength(res.text, "utf8")).toBeLessThanOrEqual(1200);
	});
});

describe("tier 3 plain spill floor", () => {
	it("routes binary/degenerate inputs directly to plain spill floor with zero errors", async () => {
		const bin = `HDR\x00\x01\x02\x03${"A".repeat(20000)}\x00END`;
		expect(isBinaryOrDegenerate(bin)).toBe(true);
		const res = await shapeOutput({
			body: bin,
			spillPath: "/tmp/bin.out",
			totalBytes: Buffer.byteLength(bin, "utf8"),
			source: "cat bin",
			maxBytes: 1024,
			config: {
				fetch: async () => {
					throw new Error("must not call fetch for binary");
				},
			},
		});
		expect(res.tier).toBe("spill");
		expect(res.fallbackReason).toBe("binary_or_degenerate");
		expect(res.text).toContain("/tmp/bin.out");
		expect(res.text).toContain("...[omitted ");
		expect(Buffer.byteLength(res.text, "utf8")).toBeLessThanOrEqual(1024);
	});

	it("catches unexpected exceptions inside shapeOutput and returns tier 3 spill floor", async () => {
		const badOptions: any = {
			spillPath: "/tmp/exc.out",
			totalBytes: 50000,
			maxBytes: 1000,
		};
		let reads = 0;
		Object.defineProperty(badOptions, "body", {
			get() {
				reads++;
				if (reads === 1) throw new Error("boom getter");
				return "safe fallback text ".repeat(100);
			},
		});
		const res = await shapeOutput(badOptions);
		expect(res.tier).toBe("spill");
		expect(res.fallbackReason).toContain("floor_error:boom getter");
		expect(res.text).toContain("/tmp/exc.out");
	});

	it("handles UTF-8 multibyte boundaries cleanly in plain spill floor", () => {
		const body = "🔥🚀".repeat(5000);
		const res = shapePlainSpill({
			body,
			spillPath: "/tmp/utf8.out",
			totalBytes: Buffer.byteLength(body, "utf8"),
			maxBytes: 1024,
		});
		expect(res.tier).toBe("spill");
		expect(res.text).not.toContain("\ufffd");
		expect(res.text).toContain("/tmp/utf8.out");
		expect(Buffer.byteLength(res.text, "utf8")).toBeLessThanOrEqual(1024);
	});
});
