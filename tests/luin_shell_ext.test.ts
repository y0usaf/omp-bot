import { expect, test } from "bun:test";
import { chmodSync, existsSync, mkdtempSync, mkdirSync, readFileSync, rmSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import luinShell from "../omp/luin-shell.ts";

function fakePi() {
	const tools = new Map();
	const handlers = {};
	let label = "";
	const pi = {
		tools,
		handlers,
		get label() {
			return label;
		},
		setLabel(value) {
			label = value;
		},
		registerTool(tool) {
			tools.set(tool.name, tool);
		},
		on(event, handler) {
			handlers[event] = handler;
		},
		registerMessageRenderer() {},
		registerCommand() {},
	};
	luinShell(pi);
	return pi;
}

async function call(pi, params, signal) {
	const tool = pi.tools.get("luin_shell");
	const result = await tool.execute("call-1", params, signal, undefined, {});
	const text = result.content.map(part => part.text).join("");
	const last = text.split("\n").at(-1) || "";
	const match = last.match(/^\[luin_shell (.*)\]$/);
	const receipt = match ? JSON.parse(match[1]) : null;
	return { result, text, receipt };
}

function mockLuin(dir, logFile) {
	const binDir = join(dir, "bin");
	mkdirSync(binDir, { recursive: true });
	const script = `#!/bin/sh
if [ -n "\${LUIN_MOCK_LOG:-}" ]; then printf '%s\\n' "$*" >> "$LUIN_MOCK_LOG"; fi
case "\${1:-}" in
realise) printf '/mock/pkgs/%s\\n' "\${2:-unknown}"; exit 0 ;;
shell)
	shift
	while [ $# -gt 0 ] && [ "$1" != "--" ]; do shift; done
	[ $# -gt 0 ] && shift
	exec "$@"
	;;
mcp)
	case "\${2:-}" in
	_grant) printf 'grant123\\n'; exit 0 ;;
	_grant-end) exit 0 ;;
	ls) printf '{"servers":[{"name":"mock-srv","tools":1}]}\\n'; exit 0 ;;
	esac
	exit 0
	;;
esac
exit 2
`;
	const bin = join(binDir, "luin");
	writeFileSync(bin, script);
	chmodSync(bin, 0o755);
	return { binDir, logFile };
}

function runtimeSpillDir() {
	const runtime = process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid()}`;
	return join(runtime, "luin", "shell-spill");
}

test("registers exactly one luin_shell tool with minimal schema and opt-in cheat sheet", () => {
	const pi = fakePi();
	expect(pi.label).toBe("Luin shell");
	expect([...pi.tools.keys()]).toEqual(["luin_shell"]);
	const tool = pi.tools.get("luin_shell");
	expect(tool.loadMode).toBe("essential");
	expect(tool.parameters.required).toEqual(["command"]);
	expect(tool.parameters.additionalProperties).toBe(false);
	expect(Object.keys(tool.parameters.properties)).toEqual([
		"command",
		"cwd",
		"packages",
		"pure",
		"timeout_sec",
		"landlock_ro",
		"landlock_rw",
		"mcp_grants",
	]);
	expect(tool.parameters.properties.command.type).toBe("string");
	expect(tool.parameters.properties.packages.type).toBe("array");
	expect(tool.parameters.properties.pure.type).toBe("boolean");
	expect(tool.parameters.properties.timeout_sec.type).toBe("number");
	const first = pi.handlers.before_agent_start({ systemPrompt: ["base"] });
	expect(first.systemPrompt[0]).toBe("base");
	expect(first.systemPrompt.some(part => part.includes("[luin_shell single-tool mode]"))).toBe(true);
	expect(first.systemPrompt.at(-1)).toContain("luin mcp ls");
	const second = pi.handlers.before_agent_start({ systemPrompt: first.systemPrompt });
	expect(second.systemPrompt.length).toBe(first.systemPrompt.length);
});

test("positive workflow: read, edit, check, mock luin mcp, packages, pure, grants", async () => {
	const pi = fakePi();
	const dir = mkdtempSync(join(tmpdir(), "luin-shell-work-"));
	const oldPath = process.env.PATH || "";
	const oldLog = process.env.LUIN_MOCK_LOG;
	const oldPure = process.env.LUIN_PURE_TEST_VAR;
	let spill;
	try {
		writeFileSync(join(dir, "input.txt"), "hello foo\n");
		const { binDir, logFile } = mockLuin(dir, join(dir, "luin.log"));
		process.env.PATH = `${binDir}:${oldPath}`;
		process.env.LUIN_MOCK_LOG = logFile;
		process.env.LUIN_PURE_TEST_VAR = "leak";

		const read = await call(pi, { command: "cat input.txt", cwd: dir });
		expect(read.receipt.exit_code).toBe(0);
		expect(read.receipt.timed_out).toBe(false);
		expect(read.receipt.resolved_pkgs).toEqual([]);
		expect(read.text).toContain("hello foo");

		const edit = await call(pi, { command: "perl -0pi -e 's/foo/bar/g' input.txt", cwd: dir });
		expect(edit.receipt.exit_code).toBe(0);
		expect(readFileSync(join(dir, "input.txt"), "utf8")).toBe("hello bar\n");

		const check = await call(pi, { command: "test \"$(cat input.txt)\" = 'hello bar' && echo CHECK_OK", cwd: dir });
		expect(check.receipt.exit_code).toBe(0);
		expect(check.text).toContain("CHECK_OK");

		const mcp = await call(pi, { command: "luin mcp ls", cwd: dir });
		expect(mcp.receipt.exit_code).toBe(0);
		expect(mcp.text).toContain("mock-srv");

		const pkg = await call(pi, { command: "echo PKG_RUN", cwd: dir, packages: ["mock#pkg"] });
		expect(pkg.receipt.exit_code).toBe(0);
		expect(pkg.text).toContain("PKG_RUN");
		expect(pkg.receipt.resolved_pkgs).toEqual(["/mock/pkgs/mock#pkg"]);

		const pure = await call(pi, { command: "printf '%s' \"${LUIN_PURE_TEST_VAR:-missing}\"", cwd: dir, pure: true });
		expect(pure.receipt.exit_code).toBe(0);
		expect(pure.text).toContain("missing");

		const grant = await call(pi, { command: "printf '%s' \"$LUIN_MCP_SESSION\"", cwd: dir, mcp_grants: ["mock-srv:fetch_*:call"] });
		expect(grant.receipt.exit_code).toBe(0);
		expect(grant.text).toContain("grant123");

		const log = readFileSync(logFile, "utf8");
		expect(log).toContain("shell mock#pkg -- sh -c echo PKG_RUN");
		expect(log).toContain("mcp _grant");
		expect(log).toContain("--rule mock-srv:fetch_*:call");
		expect(log).toContain("mcp _grant-end grant123");
	} finally {
		process.env.PATH = oldPath;
		if (oldLog === undefined) delete process.env.LUIN_MOCK_LOG;
		else process.env.LUIN_MOCK_LOG = oldLog;
		if (oldPure === undefined) delete process.env.LUIN_PURE_TEST_VAR;
		else process.env.LUIN_PURE_TEST_VAR = oldPure;
		rmSync(dir, { recursive: true, force: true });
	}
});

test("spills oversized 128 KiB output to 0600 file with bounded head and tail preview", async () => {
	const pi = fakePi();
	const { text, receipt } = await call(pi, {
		command: "python3 -c 'import sys; sys.stdout.write(\"START\" + \"x\"*131064 + \"END\")'",
		cwd: tmpdir(),
	});
	let spill;
	try {
		expect(receipt.exit_code).toBe(0);
		expect(receipt.spill_path).toBeTruthy();
		expect(receipt.spill_path.startsWith(runtimeSpillDir() + "/")).toBe(true);
		spill = receipt.spill_path;
		const info = statSync(spill);
		expect(info.mode & 0o777).toBe(0o600);
		expect(info.size).toBe(131072);
		expect(receipt.total_bytes).toBe(131072);
		expect(Buffer.byteLength(text, "utf8")).toBeLessThanOrEqual(16384);
		expect(text).toContain("START");
		expect(text).toContain("END");
		expect(text).toContain("omitted");
		const raw = readFileSync(spill, "utf8");
		expect(raw.length).toBe(131072);
		expect(raw.startsWith("START")).toBe(true);
		expect(raw.endsWith("END")).toBe(true);
	} finally {
		if (spill && existsSync(spill)) unlinkSync(spill);
	}
});

test("timeout returns structured timed_out receipt and leaves no child processes", async () => {
	const pi = fakePi();
	const dir = mkdtempSync(join(tmpdir(), "luin-shell-timeout-"));
	try {
		const started = Date.now();
		const { receipt, text } = await call(pi, {
			command: "sleep 30.4242 & echo $! > child.pid; wait",
			cwd: dir,
			timeout_sec: 0.5,
		});
		const elapsed = Date.now() - started;
		expect(receipt.timed_out).toBe(true);
		expect(receipt.exit_code).toBe(124);
		expect(elapsed).toBeLessThan(5000);
		expect(text).toContain("\"timed_out\":true");
		const pid = Number(readFileSync(join(dir, "child.pid"), "utf8").trim());
		expect(Number.isInteger(pid) && pid > 0).toBe(true);
		let alive = true;
		for (let i = 0; i < 40; i++) {
			try {
				process.kill(pid, 0);
				await Bun.sleep(25);
			} catch {
				alive = false;
				break;
			}
		}
		expect(alive).toBe(false);
		expect(existsSync(`/proc/${pid}`)).toBe(false);
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});
