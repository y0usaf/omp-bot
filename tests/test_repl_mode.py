import base64
import json
import os
import pathlib
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")
OMP = shutil.which("omp")
LUIN = "/run/luin/booted/bin/luin"
EXT_URL = pathlib.Path(os.path.join(ROOT, "omp", "repl-mode.ts")).as_uri()
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

HARNESS_SOURCE = """import replExt from "FILEURL";
const tools = new Map();
const handlers = {};
const pi = {
  tools,
  handlers,
  setLabel() {},
  registerTool(tool) { tools.set(tool.name, tool); },
  on(event, handler) { handlers[event] = handler; },
};
replExt(pi);
const tool = tools.get("codemode");
const readline = (await import("node:readline")).createInterface({ input: process.stdin });
readline.on("line", async line => {
  let request;
  try { request = JSON.parse(line); } catch { return; }
  if (request.cmd === "shutdown") {
    if (handlers.session_shutdown) handlers.session_shutdown();
    process.exit(0);
    return;
  }
  try {
    const result = await tool.execute("call", request.params, undefined, undefined, {});
    process.stdout.write(JSON.stringify({ content: result.content, details: result.details }) + "\\n");
  } catch (error) {
    process.stdout.write(JSON.stringify({ thrown: String(error && error.stack || error) }) + "\\n");
  }
});
"""


def receipt_of(result):
    text = result["content"][0]["text"]
    for line in reversed(text.splitlines()):
        if line.startswith("[codemode ") and line.endswith("]"):
            return json.loads(line[len("[codemode "):-1])
    return dict(result.get("details") or {})


def body_of(result):
    text = result["content"][0]["text"]
    lines = text.splitlines()
    if lines and lines[-1].startswith("[codemode ") and lines[-1].endswith("]"):
        return "\n".join(lines[:-1])
    return text


def marker_pids(marker):
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/cmdline", "rb") as fh:
                cmdline = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if marker in cmdline:
            found.append(int(name))
    return sorted(found)


def pid_alive(pid):
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            stat = fh.read().strip()
    except OSError:
        return False
    tail = stat[stat.rfind(")") + 2:].split(" ")
    return tail[0] not in ("Z", "X")


class Harness:
    def __init__(self, env=None):
        self.tmp = tempfile.mkdtemp(prefix="omp-repl-mode-test-")
        self.harness_path = os.path.join(self.tmp, "harness.mjs")
        with open(self.harness_path, "w", encoding="utf-8") as fh:
            fh.write(HARNESS_SOURCE.replace("FILEURL", EXT_URL))
        child_env = os.environ.copy()
        if env:
            child_env.update(env)
        self.proc = subprocess.Popen(
            [NODE, self.harness_path],
            cwd=self.tmp,
            env=child_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def call(self, params, timeout=30):
        self.proc.stdin.write(json.dumps({"params": params}) + "\n")
        self.proc.stdin.flush()
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not ready:
            raise TimeoutError(f"codemode call timed out after {timeout}s: {params}")
        line = self.proc.stdout.readline()
        if not line:
            error = self.proc.stderr.read()
            raise RuntimeError(f"harness exited: {error}")
        return json.loads(line)

    def close(self):
        try:
            if self.proc.poll() is None:
                self.proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.stdout.close()
        except Exception:
            pass
        try:
            self.proc.stderr.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)


@unittest.skipUnless(NODE, "needs node")
class CodemodeTests(unittest.TestCase):
    def test_extension_schema_and_cheat_sheet(self):
        script = """
import replExt from "FILEURL";
const tools = new Map();
const handlers = {};
let label = "";
const pi = {
  setLabel(value) { label = value; },
  registerTool(tool) { tools.set(tool.name, tool); },
  on(event, handler) { handlers[event] = handler; },
};
replExt(pi);
const tool = tools.get("codemode");
const first = handlers.before_agent_start({ systemPrompt: ["base"] });
const second = handlers.before_agent_start({ systemPrompt: first.systemPrompt });
console.log(JSON.stringify({
  label,
  names: [...tools.keys()],
  required: tool.parameters.required,
  properties: Object.keys(tool.parameters.properties),
  additionalProperties: tool.parameters.additionalProperties,
  loadMode: tool.loadMode,
  approval: tool.approval,
  cheat: first.systemPrompt.at(-1),
  cheat_idempotent: second.systemPrompt.length === first.systemPrompt.length,
}));
"""
        out = subprocess.run(
            [NODE, "--input-type=module", "-e", script.replace("FILEURL", EXT_URL)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        info = json.loads(out.stdout)
        self.assertEqual(info["label"], "CodeMode")
        self.assertEqual(info["names"], ["codemode"])
        self.assertEqual(info["required"], ["code"])
        self.assertEqual(info["properties"], ["code", "timeout_sec", "reset", "mcp_grants"])
        self.assertFalse(info["additionalProperties"])
        self.assertEqual(info["loadMode"], "essential")
        self.assertEqual(info["approval"], "write")
        self.assertIn("[codemode single-tool mode]", info["cheat"])
        self.assertIn("searchTools", info["cheat"])
        self.assertTrue(info["cheat_idempotent"])

    def test_state_persistence_and_top_level_await(self):
        harness = Harness()
        self.addCleanup(harness.close)
        first = harness.call({"code": "const x = 40; await Promise.resolve(2)"})
        self.assertTrue(first["details"]["ok"], first)
        self.assertEqual(body_of(first).strip(), "2")
        second = harness.call({"code": "x + 2"})
        self.assertEqual(body_of(second).strip(), "42")
        self.assertEqual(first["details"]["worker_pid"], second["details"]["worker_pid"])
        third = harness.call(
            {"code": "let l = 1; var v = 2; function add(a, b) { return a + b; } await Promise.resolve(); l + v"}
        )
        self.assertEqual(body_of(third).strip(), "3")
        fourth = harness.call({"code": "add(l, v) + 3"})
        self.assertEqual(body_of(fourth).strip(), "6")
        self.assertEqual(third["details"]["worker_pid"], fourth["details"]["worker_pid"])

    def test_output_spill(self):
        harness = Harness()
        self.addCleanup(harness.close)
        result = harness.call({"code": "'x'.repeat(20000)"})
        self.assertTrue(result["details"]["ok"])
        receipt = receipt_of(result)
        spill_path = receipt.get("spill_path")
        self.assertTrue(spill_path, receipt)
        self.assertTrue(spill_path.startswith(os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), "omp-repl-mode")))
        self.assertTrue(spill_path.endswith(".out"))
        self.assertTrue(os.path.isfile(spill_path))
        self.assertEqual(os.stat(spill_path).st_mode & 0o777, 0o600)
        with open(spill_path, encoding="utf-8") as fh:
            content = fh.read()
        self.assertEqual(len(content), 20001)
        self.assertTrue(content.startswith("x" * 100))
        self.assertGreater(receipt["total_bytes"], 16384)
        self.assertIn("...[omitted", result["content"][0]["text"])
        self.assertLess(len(result["content"][0]["text"]), 16384)
        os.unlink(spill_path)

    def test_oom_512m_reset_and_recovery(self):
        harness = Harness()
        self.addCleanup(harness.close)
        marker = f"omp-repl-mode-{harness.proc.pid}-"
        before = harness.call({"code": "const survived = 1; survived"})
        self.assertTrue(before["details"]["ok"])
        old_pid = before["details"]["worker_pid"]
        old_group = marker_pids(marker)
        self.assertIn(old_pid, old_group)
        started = time.time()
        result = harness.call(
            {"code": "const hog = []; while (true) { hog.push(new Array(200000).fill(Math.random())); }", "timeout_sec": 45},
            timeout=60,
        )
        elapsed = time.time() - started
        self.assertLess(elapsed, 30)
        self.assertTrue(result["details"]["reset"], result["details"])
        self.assertFalse(result["details"]["ok"])
        self.assertIn("reset", body_of(result).lower())
        self.assertIn("fresh worker", body_of(result).lower())
        deadline = time.time() + 3
        while time.time() < deadline and marker_pids(marker):
            time.sleep(0.05)
        self.assertEqual(marker_pids(marker), [], "old worker group should be fully reaped")
        self.assertFalse(pid_alive(old_pid))
        after = harness.call({"code": "const fresh = 41; fresh + 1"})
        self.assertTrue(after["details"]["ok"], after)
        self.assertEqual(body_of(after).strip(), "42")
        new_pid = after["details"]["worker_pid"]
        self.assertNotEqual(new_pid, old_pid)
        self.assertNotIn(new_pid, old_group)
        fresh_state = harness.call({"code": "typeof survived + ':' + typeof fresh"})
        self.assertEqual(body_of(fresh_state).strip(), "undefined:number")
        live = marker_pids(marker)
        self.assertIn(new_pid, live)
        self.assertFalse(any(pid in old_group for pid in live))

    def test_explicit_reset_and_timeout_reset(self):
        harness = Harness()
        self.addCleanup(harness.close)
        first = harness.call({"code": "const marker = 7; marker"})
        self.assertTrue(first["details"]["ok"])
        old_pid = first["details"]["worker_pid"]
        reset_empty = harness.call({"code": "", "reset": True})
        self.assertTrue(reset_empty["details"]["ok"], reset_empty)
        self.assertTrue(reset_empty["details"]["reset"])
        self.assertEqual(reset_empty["details"]["reset_reason"], "requested")
        self.assertNotEqual(reset_empty["details"]["worker_pid"], old_pid)
        check_state = harness.call({"code": "typeof marker"})
        self.assertEqual(body_of(check_state).strip(), "undefined")
        reset_code = harness.call({"code": "const marker = 8; marker + 1", "reset": True})
        self.assertTrue(reset_code["details"]["ok"])
        self.assertTrue(reset_code["details"]["reset"])
        self.assertEqual(body_of(reset_code).strip(), "9")
        timeout_pid = reset_code["details"]["worker_pid"]
        started = time.time()
        timed = harness.call({"code": "while (true) {}", "timeout_sec": 0.4}, timeout=10)
        self.assertLess(time.time() - started, 5)
        self.assertTrue(timed["details"]["timed_out"])
        self.assertTrue(timed["details"]["reset"])
        self.assertIn("reset", body_of(timed).lower())
        recovery = harness.call({"code": "21 * 2"})
        self.assertTrue(recovery["details"]["ok"])
        self.assertEqual(body_of(recovery).strip(), "42")
        self.assertNotEqual(recovery["details"]["worker_pid"], timeout_pid)

    def test_landlock_blocks_escape(self):
        harness = Harness()
        self.addCleanup(harness.close)
        escape = f"/tmp/omp-repl-mode-escape-{os.getpid()}-{int(time.time() * 1000)}"
        result = harness.call(
            {
                "code": (
                    "(() => { try { require('node:fs').writeFileSync(%r, 'x'); return 'WROTE'; } "
                    "catch (error) { return 'DENIED:' + error.code; } })()"
                )
                % escape
            }
        )
        self.assertTrue(result["details"]["ok"], result)
        self.assertTrue(body_of(result).strip().startswith("DENIED:"), body_of(result))
        self.assertFalse(os.path.exists(escape))
        inside = harness.call(
            {
                "code": (
                    "(await import('node:fs')).writeFileSync('inside.txt', 'ok'); "
                    "(await import('node:fs')).readFileSync('inside.txt', 'utf8')"
                )
            }
        )
        self.assertTrue(inside["details"]["ok"], inside)
        self.assertEqual(body_of(inside).strip(), "ok")
        self.assertTrue(os.path.exists(os.path.join(harness.tmp, "inside.txt")))

    def test_secret_isolation_and_mcp_grant_enforcement(self):
        harness = Harness(
            env={
                "OMP_TEST_HOST_SECRET": "supersecret-value",
                "PI_FAKE_API_TOKEN": "hidden-token",
                "OPENAI_API_KEY": "sk-host-secret",
            }
        )
        self.addCleanup(harness.close)
        env_check = harness.call(
            {
                "code": (
                    "[typeof process.env.OMP_TEST_HOST_SECRET, typeof process.env.PI_FAKE_API_TOKEN, "
                    "typeof process.env.OPENAI_API_KEY].join(',')"
                )
            }
        )
        self.assertTrue(env_check["details"]["ok"], env_check)
        self.assertEqual(body_of(env_check).strip(), "undefined,undefined,undefined")
        leak = harness.call(
            {"code": "JSON.stringify(process.env).includes('supersecret-value') || JSON.stringify(process.env).includes('sk-host-secret')"}
        )
        self.assertEqual(body_of(leak).strip(), "false")
        denied = harness.call(
            {"code": "try { tools.board({}); 'ALLOWED' } catch (error) { 'DENIED:' + error.message.includes('denied'); }"}
        )
        self.assertTrue(denied["details"]["ok"], denied)
        self.assertEqual(body_of(denied).strip(), "DENIED:true")
        cross_denied = harness.call(
            {
                "code": "try { tools.call('secret', 'secret', { command: 'list' }); 'ALLOWED' } catch (error) { 'DENIED:' + error.message.includes('denied'); }",
                "mcp_grants": ["board:*"],
            }
        )
        self.assertEqual(body_of(cross_denied).strip(), "DENIED:true")
        granted = harness.call({"code": "tools.board({})", "mcp_grants": ["board:*"]})
        self.assertTrue(granted["details"]["ok"], granted)
        self.assertIn("omp-board", body_of(granted))
        post_grant = harness.call(
            {"code": "try { tools.board({}); 'ALLOWED' } catch (error) { 'DENIED:' + error.message.includes('denied'); }"}
        )
        self.assertEqual(body_of(post_grant).strip(), "DENIED:true")

    def test_helpers_end_to_end(self):
        harness = Harness()
        self.addCleanup(harness.close)
        with open(os.path.join(harness.tmp, "dot.png"), "wb") as fh:
            fh.write(PNG)
        with open(os.path.join(harness.tmp, "big.png"), "wb") as fh:
            fh.truncate(5 * 1024 * 1024 + 1)
        search = harness.call({"code": "searchTools('board')", "mcp_grants": ["board:*"]})
        self.assertTrue(search["details"]["ok"], search)
        self.assertIn("board", body_of(search))
        self.assertIn("allowed: true", body_of(search))
        search_all = harness.call({"code": "searchTools()", "mcp_grants": ["board:*"]})
        self.assertIn("web_search", body_of(search_all))
        described = harness.call({"code": "describeTool('board')", "mcp_grants": ["board:*"]})
        self.assertTrue(described["details"]["ok"], described)
        self.assertIn("input_schema", body_of(described))
        self.assertIn("properties", body_of(described))
        described_named = harness.call({"code": "describeTool('board', 'board').ok", "mcp_grants": ["board:*"]})
        self.assertEqual(body_of(described_named).strip(), "true")
        direct = harness.call({"code": "tools.board({})", "mcp_grants": ["board:*"]})
        self.assertIn("omp-board", body_of(direct))
        explicit = harness.call({"code": "tools.call('board', 'board', {})", "mcp_grants": ["board:*"]})
        self.assertIn("omp-board", body_of(explicit))
        evaluated = harness.call({"code": "luin.eval('(+ 20 22)')"})
        self.assertTrue(evaluated["details"]["ok"], evaluated)
        self.assertEqual(body_of(evaluated).strip(), "42")
        evaluated_eq = harness.call({"code": "luin.eval('(+ 20 22)') === 42"})
        self.assertEqual(body_of(evaluated_eq).strip(), "true")
        image = harness.call({"code": "image('dot.png')"})
        self.assertTrue(image["details"]["ok"], image)
        self.assertIn("mimeType: 'image/png'", body_of(image))
        self.assertGreaterEqual(len(image["content"]), 2)
        image_part = image["content"][1]
        self.assertEqual(image_part["type"], "image")
        self.assertEqual(image_part["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(image_part["data"]), PNG)
        missing = harness.call({"code": "try { image('missing.png'); 'OK' } catch (error) { error.message }"})
        self.assertIn("not accessible", body_of(missing))
        too_big = harness.call({"code": "try { image('big.png'); 'OK' } catch (error) { error.message }"})
        self.assertIn("too large", body_of(too_big))
        unsupported = harness.call({"code": "try { image('dot.txt'); 'OK' } catch (error) { error.message }"})
        self.assertIn("unsupported image type", body_of(unsupported))

    def test_launcher_dry_run_preserves_extensions_and_pure_mode(self):
        launcher = os.path.join(ROOT, "bin", "omp-repl-mode")
        self.assertTrue(os.access(launcher, os.X_OK))
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "args.json")
            fake = os.path.join(tmp, "fake-omp")
            with open(fake, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/bin/sh\npython3 -c 'import json,sys; open(sys.argv[1], \"w\").write(json.dumps(sys.argv[2:]))' "
                    + log
                    + ' "$@"\n'
                )
            os.chmod(fake, 0o755)
            extdir = os.path.join(tmp, "ext")
            optdir = os.path.join(extdir, "optchat")
            os.makedirs(optdir)
            for name in ("crest-auth.ts", "crest-reroute.ts", "board.ts"):
                with open(os.path.join(extdir, name), "w", encoding="utf-8") as fh:
                    fh.write("export default function() {}\n")
            with open(os.path.join(optdir, "extension.ts"), "w", encoding="utf-8") as fh:
                fh.write("export default function() {}\n")
            env = os.environ.copy()
            env["OMP_BIN"] = fake
            env["OMP_EXT_DIR"] = extdir
            env["OMP_BOT_NAME"] = "Robert"
            env["PI_CODING_AGENT_DIR"] = os.path.join(tmp, "agent")
            env.pop("OMP_REPL_MODE_PURE", None)
            env.pop("OMP_BOT_EXTENSION", None)
            out = subprocess.run([launcher, "--model", "test", "hello"], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(out.returncode, 0, out.stderr)
            with open(log, encoding="utf-8") as fh:
                args = json.load(fh)
            self.assertNotIn("--no-extensions", args)
            self.assertIn("--tools", args)
            self.assertEqual(args[args.index("--tools") + 1], "codemode")
            self.assertIn("--no-lsp", args)
            for name in ("read", "write", "edit", "grep", "bash"):
                self.assertNotIn(name, args[args.index("--tools") + 1].split(","))
            expected = [
                os.path.join(ROOT, "omp", "repl-mode.ts"),
                os.path.join(ROOT, "omp", "omp-bot.ts"),
                os.path.join(ROOT, "omp", "core.ts"),
                os.path.join(ROOT, "omp", "wake.ts"),
                os.path.join(ROOT, "omp", "cwd.ts"),
                os.path.join(ROOT, "omp", "done.ts"),
                os.path.join(ROOT, "omp", "supervise.ts"),
                os.path.join(extdir, "board.ts"),
                os.path.join(extdir, "crest-auth.ts"),
                os.path.join(extdir, "crest-reroute.ts"),
                os.path.join(optdir, "extension.ts"),
            ]
            for path in expected:
                self.assertIn(path, args)
                self.assertEqual(args[args.index(path) - 1], "-e")
            self.assertIn("--config", args)
            self.assertIn(os.path.join(ROOT, "omp", "memory.yml"), args)
            self.assertEqual(args[-3:], ["--model", "test", "hello"])
            log2 = os.path.join(tmp, "args2.json")
            with open(fake, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/bin/sh\npython3 -c 'import json,sys; open(sys.argv[1], \"w\").write(json.dumps(sys.argv[2:]))' "
                    + log2
                    + ' "$@"\n'
                )
            os.chmod(fake, 0o755)
            env_nonpure = env.copy()
            env_nonpure["OMP_REPL_MODE_PURE"] = "0"
            out2 = subprocess.run([launcher, "--model", "test", "hello"], env=env_nonpure, capture_output=True, text=True, timeout=30)
            self.assertEqual(out2.returncode, 0, out2.stderr)
            with open(log2, encoding="utf-8") as fh:
                args2 = json.load(fh)
            self.assertNotIn("--tools", args2)
            self.assertNotIn("--no-extensions", args2)
            self.assertIn(os.path.join(ROOT, "omp", "repl-mode.ts"), args2)

    def test_dogfood_benchmark(self):
        harness = Harness()
        self.addCleanup(harness.close)
        warm = harness.call({"code": "1 + 1"})
        self.assertTrue(warm["details"]["ok"])
        warm_calls = 10
        warm_start = time.perf_counter()
        for _ in range(warm_calls):
            result = harness.call({"code": "1 + 1"})
            self.assertEqual(body_of(result).strip(), "2")
        warm_ms = (time.perf_counter() - warm_start) * 1000.0 / warm_calls
        sample_path = os.path.join(harness.tmp, "sample.txt")
        workflow_code = """
await (async () => {
const fsp = await import("node:fs/promises");
const original = await fsp.readFile("sample.txt", "utf8");
const patched = original.replace("old", "new");
await fsp.writeFile("sample.txt", patched);
const verify = await fsp.readFile("sample.txt", "utf8");
const size = (await fsp.stat("sample.txt")).size;
const evaluated = await luin.eval("(+ 20 22)");
return { original: original.split("\\n")[0], verify: verify.split("\\n")[0], size, evaluated };
})();
"""
        repl_times = []
        shell_times = []
        work = harness.tmp
        run_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "USER": os.environ.get("USER", ""),
            "LOGNAME": os.environ.get("LOGNAME", os.environ.get("USER", "")),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", ""),
        }
        for _ in range(5):
            with open(sample_path, "w", encoding="utf-8") as fh:
                fh.write("old line\nsecond\nthird\n")
            started = time.perf_counter()
            result = harness.call({"code": workflow_code})
            repl_times.append((time.perf_counter() - started) * 1000.0)
            self.assertTrue(result["details"]["ok"], result)
            self.assertIn("original: 'old line'", body_of(result))
            self.assertIn("verify: 'new line'", body_of(result))
            self.assertIn("evaluated: 42", body_of(result))
            with open(sample_path, "w", encoding="utf-8") as fh:
                fh.write("old line\nsecond\nthird\n")
            started = time.perf_counter()
            steps = [
                [LUIN, "shell", "--cwd", work, "--landlock-rw", work, "--", "cat", sample_path],
                [
                    LUIN,
                    "shell",
                    "--cwd",
                    work,
                    "--landlock-rw",
                    work,
                    "--",
                    "sh",
                    "-c",
                    "sed -i 's/old/new/' sample.txt",
                ],
                [LUIN, "shell", "--cwd", work, "--landlock-rw", work, "--", "cat", sample_path],
                [LUIN, "shell", "--cwd", work, "--landlock-rw", work, "--", "wc", "-c", sample_path],
                [LUIN, "shell", "eval", "(+ 20 22)"],
            ]
            for step in steps:
                run = subprocess.run(step, cwd=work, env=run_env, capture_output=True, text=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)
            shell_times.append((time.perf_counter() - started) * 1000.0)
        report = {
            "warm_repl_turn_ms": round(warm_ms, 2),
            "warm_repl_calls": warm_calls,
            "repl_workflow_ms_avg": round(sum(repl_times) / len(repl_times), 2),
            "repl_workflow_ms_runs": [round(value, 2) for value in repl_times],
            "shell_workflow_ms_avg": round(sum(shell_times) / len(shell_times), 2),
            "shell_workflow_ms_runs": [round(value, 2) for value in shell_times],
            "shell_spawns": 5,
            "speedup": round((sum(shell_times) / len(shell_times)) / (sum(repl_times) / len(repl_times)), 2),
        }
        print("BENCHMARK", json.dumps(report, sort_keys=True))
        self.assertLess(report["repl_workflow_ms_avg"], report["shell_workflow_ms_avg"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
