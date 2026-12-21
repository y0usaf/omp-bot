import { afterEach, beforeEach, describe, expect, it } from "bun:test";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { DEFAULT_INLINE_LIMIT, clipped, inlineLimit } from "../omp/repl-mode.ts";

describe("repl-mode inline limit", () => {
	const saved: Record<string, string | undefined> = {};
	let runtimeDir = "";

	beforeEach(() => {
		for (const key of ["OMP_REPL_MODE_INLINE_LIMIT", "OMP_SPOTLIGHT_DISABLED", "XDG_RUNTIME_DIR"]) {
			saved[key] = process.env[key];
		}
		runtimeDir = mkdtempSync(join(tmpdir(), "repl-inline-"));
		process.env.XDG_RUNTIME_DIR = runtimeDir;
		process.env.OMP_SPOTLIGHT_DISABLED = "1";
		delete process.env.OMP_REPL_MODE_INLINE_LIMIT;
	});

	afterEach(() => {
		for (const [key, val] of Object.entries(saved)) {
			if (val === undefined) delete process.env[key];
			else process.env[key] = val;
		}
		if (runtimeDir) rmSync(runtimeDir, { recursive: true, force: true });
	});

	it("defaults to 9216 bytes and ignores invalid overrides", () => {
		expect(DEFAULT_INLINE_LIMIT).toBe(9216);
		expect(inlineLimit()).toBe(9216);
		process.env.OMP_REPL_MODE_INLINE_LIMIT = "";
		expect(inlineLimit()).toBe(9216);
		process.env.OMP_REPL_MODE_INLINE_LIMIT = "not-a-number";
		expect(inlineLimit()).toBe(9216);
		process.env.OMP_REPL_MODE_INLINE_LIMIT = "0";
		expect(inlineLimit()).toBe(9216);
		process.env.OMP_REPL_MODE_INLINE_LIMIT = "-100";
		expect(inlineLimit()).toBe(9216);
	});

	it("honors OMP_REPL_MODE_INLINE_LIMIT override", () => {
		process.env.OMP_REPL_MODE_INLINE_LIMIT = "4096";
		expect(inlineLimit()).toBe(4096);
		process.env.OMP_REPL_MODE_INLINE_LIMIT = "20000";
		expect(inlineLimit()).toBe(20000);
		process.env.OMP_REPL_MODE_INLINE_LIMIT = "100";
		expect(inlineLimit()).toBe(256);
	});

	it("spills above 9216 and keeps spotlight output plus receipt safely under 9216 bytes", async () => {
		const inlineBody = Array.from({ length: 200 }, (_, i) => `line-${i}-${"a".repeat(30)}`).join("\n");
		expect(Buffer.byteLength(inlineBody, "utf8")).toBeLessThan(9216);
		const kept = await clipped(inlineBody, "echo ok");
		expect(kept.spillPath).toBeUndefined();
		expect(kept.text).toBe(inlineBody);

		const largeBody = Array.from({ length: 400 }, (_, i) => `line-${i}-${"x".repeat(30)}`).join("\n");
		expect(Buffer.byteLength(largeBody, "utf8")).toBeGreaterThan(9216);
		const shaped = await clipped(largeBody, "grep line-399");
		expect(shaped.spillPath).toBeTruthy();
		expect(shaped.spotlight).toBeDefined();
		const receipt = `[py ${JSON.stringify({
			ok: true,
			exit_code: 0,
			duration_ms: 12,
			language: "leash",
			reset: false,
			spill_path: shaped.spillPath,
			total_bytes: shaped.totalBytes,
			spotlight_tier: shaped.spotlight?.tier,
		})}]`;
		const totalBytes = Buffer.byteLength(`${shaped.text}\n${receipt}`, "utf8");
		expect(totalBytes).toBeLessThanOrEqual(9216);
	});

	it("respects OMP_REPL_MODE_INLINE_LIMIT for spill threshold and shaped budget", async () => {
		const mediumBody = Array.from({ length: 300 }, (_, i) => `row-${i}-${"b".repeat(30)}`).join("\n");
		const mediumLen = Buffer.byteLength(mediumBody, "utf8");
		expect(mediumLen).toBeGreaterThan(9216);
		expect(mediumLen).toBeLessThan(20000);

		process.env.OMP_REPL_MODE_INLINE_LIMIT = "20000";
		const unspilled = await clipped(mediumBody, "cat medium");
		expect(unspilled.spillPath).toBeUndefined();

		process.env.OMP_REPL_MODE_INLINE_LIMIT = "4096";
		const smallSpill = await clipped(mediumBody, "grep row-10");
		expect(smallSpill.spillPath).toBeTruthy();
		expect(Buffer.byteLength(smallSpill.text, "utf8")).toBeLessThanOrEqual(4096 - 768);
	});
});
