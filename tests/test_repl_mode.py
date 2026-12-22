import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OMP = shutil.which("omp")
LAUNCHER = os.path.join(ROOT, "bin", "omp-repl-mode")
LUIN_SHELL_BIN = os.environ.get("OMP_REPL_LUIN_SHELL_BIN") or "/run/luin/booted/bin/luin-shell"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
BRIDGED_EXT = """import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
export default function(pi: ExtensionAPI): void {
  const T = pi.typebox.Type;
  const echo = (name: string, parameters: any) => pi.registerTool({
    name, label: name, description: "Fake " + name, parameters,
    async execute(_id, params) { return { content: [{ type: "text", text: name.toUpperCase() + ":" + JSON.stringify(params) }] }; },
  });
  echo("board_read", T.Object({ id: T.Optional(T.String()), topic: T.Optional(T.String()), after_seq: T.Optional(T.Integer()) }));
  echo("board_post", T.Object({ topic: T.String(), body: T.String(), to: T.Optional(T.Array(T.String())), reply_to: T.Optional(T.String()) }));
  echo("board_claim", T.Object({ unit: T.String(), ttl_ms: T.Optional(T.Integer()) }));
  echo("board_release", T.Object({ unit: T.String(), done: T.Optional(T.Boolean()) }));
  echo("zoom", T.Object({ id: T.Number(), n: T.Number(), step: T.Optional(T.Number()) }));
  echo("secret", T.Object({ action: T.String(), name: T.Optional(T.String()), reason: T.Optional(T.String()) }));
}
"""
FAKE_SECRET_CLI = """#!/bin/sh
if [ "$1" = run ]; then
  shift
  while [ "$#" -gt 0 ] && [ "$1" != -- ]; do export "SECRET_$1=value-of-$1"; shift; done
  shift
  exec "$@"
fi
printf 'SYSTEM-SECRET:%s\\n' "$*"
"""
BRAND_WORDS = ("leash", "lean-repl", "luin-shell", "lean-grep", "luin-grep")
PROBE_EXT = """import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
export default function(pi: ExtensionAPI): void {
  pi.registerTool({
    name: "probe_tool", label: "probe", description: "Probe extension tool for tests",
    parameters: pi.typebox.Type.Object({ text: pi.typebox.Type.Optional(pi.typebox.Type.String()) }),
    async execute(_id, params) { return { content: [{ type: "text", text: "PROBE:" + JSON.stringify(params) }] }; },
  });
  pi.registerTool({
    name: "board_post", label: "board", description: "Board post fake",
    parameters: pi.typebox.Type.Object({ topic: pi.typebox.Type.Optional(pi.typebox.Type.String()), body: pi.typebox.Type.Optional(pi.typebox.Type.String()) }),
    async execute(_id, params) { return { content: [{ type: "text", text: "BOARD:" + JSON.stringify(params) }] }; },
  });
}
"""


def receipt_of(result):
    text = result["content"][0]["text"]
    for line in reversed(text.splitlines()):
        for tag in ("[py ", "[bash "):
            if line.startswith(tag) and line.endswith("]"):
                return json.loads(line[len(tag):-1])
    return dict(result.get("details") or {})


def body_of(result):
    text = result["content"][0]["text"]
    lines = text.splitlines()
    if lines and lines[-1].startswith(("[py ", "[bash ")) and lines[-1].endswith("]"):
        return "\n".join(lines[:-1])
    return text


class ScriptedModel:
    def __init__(self, script):
        self.script = list(script)
        self.index = 0
        self.tool_lists = []
        self.tool_defs = []
        self.systems = []
        self.tool_results = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, kind, body):
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def stream_tool(self, name, args, call_id):
                delta = {"role": "assistant", "content": "", "tool_calls": [{"index": 0, "id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
                body = "data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "fake-1", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}) + "\n\n"
                body += "data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "fake-1", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}) + "\n\n"
                body += "data: [DONE]\n\n"
                self.send("text/event-stream", body.encode())

            def stream_text(self, text):
                body = "data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "fake-1", "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]}) + "\n\n"
                body += "data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "fake-1", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}) + "\n\n"
                body += "data: [DONE]\n\n"
                self.send("text/event-stream", body.encode())

            def do_GET(self):
                self.send("application/json", json.dumps({"data": [{"id": "fake-1", "object": "model"}]}).encode())

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                msgs = req.get("messages", [])
                names = [tool.get("function", {}).get("name") for tool in req.get("tools", [])]
                outer.tool_lists.append(names)
                outer.tool_defs.append(req.get("tools", []))
                outer.systems.append("\n".join(m.get("content") if isinstance(m.get("content"), str) else json.dumps(m.get("content")) for m in msgs if m.get("role") in ("system", "developer")))
                tool_msgs = [m for m in msgs if m.get("role") == "tool"]
                if tool_msgs:
                    outer.tool_results = tool_msgs
                if not names:
                    self.stream_text("391")
                    return
                step = outer.script[outer.index] if outer.index < len(outer.script) else None
                if step is not None and msgs and msgs[-1].get("role") in ("user", "tool"):
                    outer.index += 1
                    self.stream_tool(step[0], step[1], "call_%d" % outer.index)
                    return
                self.stream_text("DONE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def isolated_env(tmp, extra=None):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": tmp,
        "USER": os.environ.get("USER", "user"),
        "LOGNAME": os.environ.get("LOGNAME", os.environ.get("USER", "user")),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TERM": "dumb",
        "XDG_RUNTIME_DIR": os.path.join(tmp, "run"),
        "XDG_CONFIG_HOME": os.path.join(tmp, "xdg/config"),
        "XDG_STATE_HOME": os.path.join(tmp, "xdg/state"),
        "XDG_CACHE_HOME": os.path.join(tmp, "xdg/cache"),
        "XDG_DATA_HOME": os.path.join(tmp, "xdg/data"),
        "OMP_EXT_DIR": os.path.join(tmp, "ext"),
    }
    for key in ("run", "xdg/config", "xdg/state", "xdg/cache", "xdg/data", "ext", "work"):
        os.makedirs(os.path.join(tmp, key), exist_ok=True)
    if extra:
        env.update(extra)
    return env


def prepare_session(tmp, model, config_extra=""):
    agent = os.path.join(tmp, ".omp/agent")
    os.makedirs(agent, exist_ok=True)
    with open(os.path.join(agent, "models.yml"), "w", encoding="utf-8") as fh:
        fh.write("providers:\n  fake:\n    baseUrl: http://127.0.0.1:%d/v1\n    apiKey: fake\n    api: openai-completions\n    models:\n      - id: fake-1\n        name: Fake\n        contextWindow: 128000\n        maxTokens: 4096\n        input: [text]\n" % model.port)
    with open(os.path.join(agent, "config.yml"), "w", encoding="utf-8") as fh:
        fh.write("setupVersion: 3\ndev:\n  autoqa: false\nstartup:\n  checkUpdate: false\n" + config_extra)


def run_json(argv, env, cwd, timeout=120):
    proc = subprocess.run(argv, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    events = []
    for line in proc.stdout.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    return proc, events


class LauncherTests(unittest.TestCase):
    def test_lang_flag_and_optchat_preserved(self):
        tmp = tempfile.mkdtemp(prefix="omp-repl-launcher-")
        self.addCleanup(shutil.rmtree, tmp, True)
        args_log = os.path.join(tmp, "args.json")
        lang_log = os.path.join(tmp, "lang.txt")
        fake = os.path.join(tmp, "fake-omp")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$ARGS_LOG\"\nprintf '%s' \"${OMP_REPL_MODE_LANG-}\" > \"$LANG_LOG\"\n")
        os.chmod(fake, 0o755)
        extdir = os.path.join(tmp, "ext")
        optdir = os.path.join(extdir, "optchat")
        os.makedirs(optdir)
        for name in ("crest-auth.ts", "crest-reroute.ts", "board.ts"):
            with open(os.path.join(extdir, name), "w", encoding="utf-8") as fh:
                fh.write("export default function() {}\n")
        with open(os.path.join(optdir, "extension.ts"), "w", encoding="utf-8") as fh:
            fh.write("export default function() {}\n")
        env = isolated_env(tmp, {
            "OMP_BIN": fake,
            "OMP_EXT_DIR": extdir,
            "OMP_BOT_NAME": "Robert",
            "OMP_BOT_OPTCHAT": optdir,
            "PI_CODING_AGENT_DIR": os.path.join(tmp, ".omp/agent"),
            "ARGS_LOG": args_log,
            "LANG_LOG": lang_log,
        })
        out = subprocess.run([LAUNCHER, "--lang", "js", "--model", "test", "hello"], env=env, cwd=tmp, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        with open(args_log, encoding="utf-8") as fh:
            args = [line for line in fh.read().splitlines()]
        with open(lang_log, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "js")
        self.assertNotIn("--lang", args)
        self.assertNotIn("--tools", args)
        self.assertIn("--no-lsp", args)
        self.assertEqual(args[-3:], ["--model", "test", "hello"])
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
        bad = subprocess.run([LAUNCHER, "--lang", "ruby", "hello"], env=env, cwd=tmp, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("--lang", bad.stderr)


@unittest.skipUnless(OMP, "needs omp")
class LiveCodemodeTests(unittest.TestCase):
    def run_session(self, language, script, extra_ext=None, cwd_files=None, env_extra=None):
        tmp = tempfile.mkdtemp(prefix="omp-repl-live-")
        self.addCleanup(shutil.rmtree, tmp, True)
        model = ScriptedModel(script)
        self.addCleanup(model.close)
        env = isolated_env(tmp, env_extra)
        prepare_session(tmp, model)
        work = os.path.join(tmp, "work")
        for name, data in (cwd_files or {}).items():
            with open(os.path.join(work, name), "wb") as fh:
                fh.write(data)
        argv = [LAUNCHER] + (["--lang", language] if language in ("py", "js") else []) + ["--model", "fake/fake-1", "-p", "--no-session", "--mode", "json", "--no-extensions"]
        if extra_ext:
            ext_path = os.path.join(tmp, "extra.ts")
            with open(ext_path, "w", encoding="utf-8") as fh:
                fh.write(extra_ext)
            argv += ["-e", ext_path]
        argv.append("hi")
        proc, events = run_json(argv, env, work)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        tool_name = "bash" if language in ("luin-shell", "luin", "leash") else "py"
        results = []
        for event in events:
            if event.get("type") == "tool_execution_end" and event.get("toolName") == tool_name:
                results.append(event.get("result"))
        return tmp, work, model, results

    def assert_single_bash_only(self, model):
        agent_lists = [names for names in model.tool_lists if names]
        self.assertTrue(agent_lists)
        for names in agent_lists:
            self.assertEqual(names, ["bash"])

    def assert_single_tool_only(self, model):
        agent_lists = [names for names in model.tool_lists if names]
        self.assertTrue(agent_lists)
        for names in agent_lists:
            self.assertEqual(names, ["py"])
        for forbidden in ("read", "write", "edit", "grep", "bash", "find", "ls", "eval"):
            self.assertNotIn(forbidden, agent_lists[0])

    def assert_image_content(self, result):
        self.assertTrue(result["details"].get("ok"))
        parts = [part for part in result["content"] if part.get("type") == "image"]
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0]["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(parts[0]["data"]), PNG)

    def assert_spill(self, result, tmp):
        receipt = receipt_of(result)
        spill_path = receipt.get("spill_path")
        self.assertTrue(spill_path, receipt)
        runtime = os.path.join(tmp, "run")
        self.assertTrue(spill_path.startswith(os.path.join(runtime, "omp-repl-mode")))
        self.assertTrue(os.path.isfile(spill_path))
        self.assertEqual(os.stat(spill_path).st_mode & 0o777, 0o600)
        self.assertGreater(os.path.getsize(spill_path), 16384)
        self.assertGreater(receipt.get("total_bytes", 0), 16384)
        self.assertIn("full output: " + spill_path, result["content"][0]["text"])
        with open(spill_path, encoding="utf-8") as fh:
            self.assertIn("\n" + fh.read().rstrip("\n").splitlines()[-1][-200:], "\n" + result["content"][0]["text"])
        self.assertLessEqual(len(result["content"][0]["text"].encode()), 9216)

    def test_python_codemode_live(self):
        script = [
            {"code": "s = 40\nawait asyncio.sleep(0.01)\nprint(s + 2)"},
            {"code": "print(s + 2)"},
            {"code": "from pathlib import Path\nimport subprocess\nPath('work.txt').write_text('old line\\n')\nPath('work.txt').write_text(Path('work.txt').read_text().replace('old','new'))\nprint(Path('work.txt').read_text().strip())\nprint(subprocess.run(['/bin/sh','-c','printf subok'], capture_output=True, text=True).stdout)"},
            {"code": "res = image('dot.png')\nprint('IMG', res['mimeType'], res['bytes'])"},
            {"code": "print('SEARCH', [x['name'] for x in searchTools('probe')])\nd = describeTool('probe_tool')\nprint('DESC', sorted(d['input_schema']['properties'].keys()))\nprint('T1', await tools.probe_tool({'text': 'a'}))\nprint('T2', await mcp.board_post({'topic': 't'}))\nprint('FILTER', [x['name'] for x in searchTools() if x['name'] in ('read','bash','eval','py')])"},
            {"code": "for i in range(800): print('x' * 30)"},
            {"code": "z = 5\nprint(z)"},
            {"code": "print('z' in globals())", "reset": True},
            {"code": "print('z' in globals())"},
        ]
        steps = [("py", item) for item in script]
        tmp, work, model, results = self.run_session("py", steps, extra_ext=PROBE_EXT, cwd_files={"dot.png": PNG})
        self.assertEqual(len(results), len(script))
        self.assert_single_tool_only(model)
        self.assertEqual(body_of(results[0]).strip(), "42")
        self.assertEqual(body_of(results[1]).strip(), "42")
        self.assertIn("new line", body_of(results[2]))
        self.assertIn("subok", body_of(results[2]))
        with open(os.path.join(work, "work.txt"), encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), "new line")
        self.assert_image_content(results[3])
        self.assertIn("image/png", body_of(results[3]))
        bridge_body = body_of(results[4])
        self.assertIn("probe_tool", bridge_body)
        self.assertIn("text", bridge_body)
        self.assertIn("T1 PROBE:", bridge_body)
        self.assertIn('"text":"a"', bridge_body)
        self.assertIn("T2 BOARD:", bridge_body)
        self.assertIn("FILTER []", bridge_body)
        self.assert_spill(results[5], tmp)
        self.assertEqual(body_of(results[6]).strip(), "5")
        self.assertEqual(body_of(results[7]).strip(), "False")
        self.assertTrue(results[7]["details"]["reset"])
        self.assertEqual(results[7]["details"]["reset_reason"], "requested")
        self.assertEqual(body_of(results[8]).strip(), "False")

    def test_js_codemode_live(self):
        script = [
            {"code": "const s = 40\nawait Promise.resolve()\nconsole.log(s + 2)"},
            {"code": "console.log(s + 2)"},
            {"code": "const fs = await import('node:fs')\nconst cp = await import('node:child_process')\nfs.writeFileSync('work.txt', 'old line\\n')\nfs.writeFileSync('work.txt', fs.readFileSync('work.txt', 'utf8').replace('old','new'))\nconsole.log(fs.readFileSync('work.txt','utf8').trim())\nconsole.log(cp.execSync('/bin/sh -c \"printf subok\"').toString())"},
            {"code": "const res = image('dot.png')\nconsole.log('IMG', res.mimeType, res.bytes)"},
            {"code": "console.log('SEARCH', JSON.stringify(searchTools('probe').map(x=>x.name)))\nconsole.log('DESC', Object.keys(describeTool('probe_tool').input_schema.properties))\nconsole.log('T1', await tools.probe_tool({ text: 'a' }))\nconsole.log('T2', await mcp.board_post({ topic: 't' }))\nconsole.log('FILTER', JSON.stringify(searchTools().filter(x => ['read','bash','eval','py'].includes(x.name))))"},
            {"code": "for (let i = 0; i < 800; i++) console.log('x'.repeat(30))"},
            {"code": "let z = 5\nconsole.log(z)"},
            {"code": "console.log(typeof z)", "reset": True},
            {"code": "console.log(typeof z)"},
        ]
        steps = [("py", item) for item in script]
        tmp, work, model, results = self.run_session("js", steps, extra_ext=PROBE_EXT, cwd_files={"dot.png": PNG})
        self.assertEqual(len(results), len(script))
        self.assert_single_tool_only(model)
        self.assertEqual(body_of(results[0]).strip(), "42")
        self.assertEqual(body_of(results[1]).strip(), "42")
        self.assertIn("new line", body_of(results[2]))
        self.assertIn("subok", body_of(results[2]))
        with open(os.path.join(work, "work.txt"), encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), "new line")
        self.assert_image_content(results[3])
        self.assertIn("image/png", body_of(results[3]))
        bridge_body = body_of(results[4])
        self.assertIn("probe_tool", bridge_body)
        self.assertIn("text", bridge_body)
        self.assertIn("T1 PROBE:", bridge_body)
        self.assertIn('"text":"a"', bridge_body)
        self.assertIn("T2 BOARD:", bridge_body)
        self.assertIn("FILTER []", bridge_body)
        self.assert_spill(results[5], tmp)
        self.assertEqual(body_of(results[6]).strip(), "5")
        self.assertEqual(body_of(results[7]).strip(), "undefined")
        self.assertTrue(results[7]["details"]["reset"])
        self.assertEqual(results[7]["details"]["reset_reason"], "requested")
        self.assertEqual(body_of(results[8]).strip(), "undefined")

    def test_direct_omp_extension_calltool_py_and_js(self):
        for language, code, expected in (("py", "print(await asyncio.sleep(0, result=40) + 2)", "42"), ("js", "console.log((await Promise.resolve(40)) + 2)", "42")):
            tmp = tempfile.mkdtemp(prefix="omp-repl-direct-")
            self.addCleanup(shutil.rmtree, tmp, True)
            model = ScriptedModel([("py", {"code": code})])
            self.addCleanup(model.close)
            env = isolated_env(tmp, {"OMP_REPL_MODE_LANG": language})
            prepare_session(tmp, model)
            argv = [OMP, "-p", "--no-session", "--mode", "json", "--no-extensions", "--extension", os.path.join(ROOT, "omp", "repl-mode.ts"), "--model", "fake/fake-1", "--no-lsp", "hi"]
            proc, events = run_json(argv, env, os.path.join(tmp, "work"))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            results = [event.get("result") for event in events if event.get("type") == "tool_execution_end" and event.get("toolName") == "py"]
            self.assertEqual(len(results), 1, proc.stderr)
            self.assertEqual(body_of(results[0]).strip(), expected)
            agent_lists = [names for names in model.tool_lists if names]
            self.assertEqual(agent_lists[0], ["py"])

    def test_no_bridge_mode_py(self):
        tmp = tempfile.mkdtemp(prefix="omp-repl-nobridge-")
        self.addCleanup(shutil.rmtree, tmp, True)
        model = ScriptedModel([("py", {"code": "print('tools' in globals(), 'mcp' in globals(), 'searchTools' in globals(), callable(image))"})])
        self.addCleanup(model.close)
        env = isolated_env(tmp, {"OMP_REPL_MODE_LANG": "py", "OMP_REPL_MODE_NO_BRIDGE": "1"})
        prepare_session(tmp, model)
        argv = [OMP, "-p", "--no-session", "--mode", "json", "--no-extensions", "--extension", os.path.join(ROOT, "omp", "repl-mode.ts"), "--model", "fake/fake-1", "--no-lsp", "hi"]
        proc, events = run_json(argv, env, os.path.join(tmp, "work"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        results = [event.get("result") for event in events if event.get("type") == "tool_execution_end" and event.get("toolName") == "py"]
        self.assertEqual(len(results), 1, proc.stderr)
        self.assertEqual(body_of(results[0]).strip(), "False False False True")
        agent_lists = [names for names in model.tool_lists if names]
        self.assertEqual(agent_lists[0], ["py"])

    @unittest.skipUnless(os.path.isfile(LUIN_SHELL_BIN), "needs luin-shell")
    def test_luin_shell_repl_live(self):
        script = [
            {"command": "export LUIN_TOKEN=abc123\ncd work\nmkdir -p sub\ncd sub\n,(define lx 41)\necho $LUIN_TOKEN\npwd"},
            {"command": "echo $LUIN_TOKEN\npwd\n,(+ lx 1)"},
            {"command": "echo old > note.txt\ncat note.txt"},
            {"command": "python3 -c \"from pathlib import Path; p=Path('note.txt'); p.write_text(p.read_text().replace('old','new')); print(p.read_text().strip())\""},
            {"command": "test -f note.txt && cat note.txt"},
            {"command": "python3 -c \"print('x'*30); [print('x'*30) for _ in range(900)]\""},
            {"command": "sleep 5", "timeout_sec": 0.5},
            {"command": "echo recovered"},
            {"command": "", "reset": True},
            {"command": "printf '%s|%s\\n' \"${LUIN_TOKEN:-unset}\" \"$(pwd)\""},
            {"command": ",lx"},
        ]
        steps = [("bash", item) for item in script]
        tmp, work, model, results = self.run_session("luin-shell", steps, env_extra={"OMP_REPL_MODE_LANG": "luin-shell", "OMP_REPL_SHELL_BIN": LUIN_SHELL_BIN})
        self.assertEqual(len(results), len(script))
        self.assert_single_bash_only(model)
        sub = os.path.join(work, "sub")
        body0 = body_of(results[0])
        self.assertIn("abc123", body0)
        self.assertTrue(body0.strip().splitlines()[-1].endswith(sub))
        body1 = body_of(results[1])
        self.assertIn("abc123", body1)
        self.assertIn("42", body1.strip().splitlines())
        self.assertTrue(body1.strip().splitlines()[-2].endswith(sub))
        self.assertEqual(body_of(results[2]).strip(), "old")
        self.assertEqual(body_of(results[3]).strip(), "new")
        self.assertEqual(body_of(results[4]).strip(), "new")
        self.assert_spill(results[5], tmp)
        self.assertFalse(results[6]["details"]["ok"])
        self.assertEqual(results[6]["details"]["exit_code"], 124)
        self.assertTrue(results[6]["details"]["timed_out"])
        self.assertIn("timed out", body_of(results[6]))
        self.assertEqual(body_of(results[7]).strip(), "recovered")
        self.assertEqual(results[8]["details"]["reset"], True)
        self.assertEqual(results[8]["details"]["reset_reason"], "requested")
        self.assertEqual(body_of(results[8]).strip(), "bash: reset")
        self.assertIn("unset|" + work, body_of(results[9]).strip())
        self.assertIn("unbound variable", body_of(results[10]))
        self.assertIn("lx", body_of(results[10]))

    @unittest.skipUnless(os.path.isfile(LUIN_SHELL_BIN), "needs luin-shell")
    def test_exclusive_bash_bridges_every_tool_as_a_command(self):
        sysbin = tempfile.mkdtemp(prefix="omp-repl-sysbin-")
        self.addCleanup(shutil.rmtree, sysbin, True)
        with open(os.path.join(sysbin, "secret"), "w", encoding="utf-8") as fh:
            fh.write(FAKE_SECRET_CLI)
        os.chmod(os.path.join(sysbin, "secret"), 0o755)
        foreign = os.path.join(sysbin, "omp", "mcp-foreign", "bin")
        os.makedirs(foreign)
        for name in ("board", "zoom", "mcp"):
            with open(os.path.join(foreign, name), "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho FOREIGN\n")
            os.chmod(os.path.join(foreign, name), 0o755)
        script = [
            {"command": "mcp list"},
            {"command": "board read --id 01ABC"},
            {"command": "board post --topic t/x --body hello --to Lloyd --to Robert"},
            {"command": "board claim --unit 01ABC"},
            {"command": "board release --unit 01ABC --done"},
            {"command": "zoom --id 3 --n 1 --step 2"},
            {"command": "mcp call secret --action request --name GITHUB_TOKEN --reason ci"},
            {"command": "secret run GITHUB_TOKEN -- sh -c 'echo got=$SECRET_GITHUB_TOKEN'"},
            {"command": "secret list"},
            {"command": "for c in board zoom secret mcp; do command -v $c; done"},
        ]
        env = {"OMP_REPL_MODE_LANG": "leash", "PATH": foreign + os.pathsep + sysbin + os.pathsep + os.environ.get("PATH", "")}
        tmp, work, model, results = self.run_session("leash", [("bash", item) for item in script], extra_ext=BRIDGED_EXT, env_extra=env)
        self.assertEqual(len(results), len(script))
        self.assert_single_bash_only(model)
        bodies = [body_of(result).strip() for result in results]
        for name in ("board claim", "board post", "board read", "board release", "secret", "zoom"):
            self.assertTrue(any(line.startswith(name + " ") for line in bodies[0].splitlines()), (name, bodies[0]))
        self.assertEqual(json.loads(bodies[1].split(":", 1)[1]), {"id": "01ABC"})
        self.assertEqual(json.loads(bodies[2].split(":", 1)[1]), {"topic": "t/x", "body": "hello", "to": ["Lloyd", "Robert"]})
        self.assertEqual(json.loads(bodies[3].split(":", 1)[1]), {"unit": "01ABC"})
        self.assertEqual(json.loads(bodies[4].split(":", 1)[1]), {"unit": "01ABC", "done": True})
        self.assertEqual(json.loads(bodies[5].split(":", 1)[1]), {"id": 3, "n": 1, "step": 2})
        self.assertEqual(bodies[6], 'SECRET:{"action":"request","name":"GITHUB_TOKEN","reason":"ci"}')
        self.assertEqual(bodies[7], "got=value-of-GITHUB_TOKEN")
        self.assertEqual(bodies[8], "SYSTEM-SECRET:list")
        paths = bodies[9].splitlines()
        self.assertEqual(paths[2], os.path.join(sysbin, "secret"))
        bridge = os.path.dirname(paths[3])
        self.assertTrue(bridge.startswith(os.path.join(tmp, "run", "omp")), bridge)
        self.assertEqual(paths[:2], [os.path.join(bridge, "board"), os.path.join(bridge, "zoom")])
        self.assertNotIn("FOREIGN", "\n".join(bodies))
        for defs in [d for d in model.tool_defs if d]:
            self.assertEqual([d["function"]["name"] for d in defs], ["bash"])
            description = defs[0]["function"]["description"]
            self.assertTrue(description.startswith("Persistent bash shell."), description)
            self.assertIn("secret run NAME -- CMD", description)
            self.assertIn("mcp list", description)
            for word in BRAND_WORDS:
                self.assertNotIn(word, description.lower())
        system = [text for text in model.systems if "## MCP Commands" in text][0]
        self.assertIn("- `board`: claim, post, read, release", system)
        self.assertIn("- `zoom`", system)
        self.assertIn("- `mcp call secret`", system)
        for result in results:
            footer = result["content"][0]["text"].splitlines()[-1]
            self.assertTrue(footer.startswith("[bash "), footer)
            for word in BRAND_WORDS:
                self.assertNotIn(word, footer)

    @unittest.skipUnless(os.path.isfile(LUIN_SHELL_BIN), "needs luin-shell")
    def pipe_codes(self, shell, commands):
        tmp, work, model, results = self.run_session("leash", [("bash", item) for item in commands], env_extra={"OMP_REPL_MODE_LANG": "leash", "OMP_REPL_SHELL_BIN": shell})
        self.assertEqual(len(results), len(commands))
        for message in model.tool_results:
            self.assertNotIn("PIPESTATUS", json.dumps(message))
            self.assertNotIn("pipe_exit_codes", json.dumps(message))
        return [(body_of(item), item["details"]["exit_code"], item["details"].get("pipe_exit_codes")) for item in results]

    def test_exit_codes_of_every_part_of_the_last_pipeline(self):
        cases = [
            ("(exit 1) | tail", "", 0, [1, 0]),
            ("echo a\necho b\n(exit 4) | cat | (exit 3)", "a\nb", 3, [4, 0, 3]),
            ("(exit 5) | tail # note", "", 0, [5, 0]),
            ("(exit 6) | cat <<'X'\nbody $x\nX", "body $x", 0, [6, 0]),
            ("(exit 1) | true &", "", 0, [0]),
            ("wait; (exit 1) | tail; echo done", "done", 0, [0]),
            ("set -e; false | true", "", 0, [1, 0]),
            ("set -e; false", None, 1, None),
            ("exit 3", None, 3, None),
            ("if then", None, 2, None),
            ("set -o pipefail; (exit 8) | cat", "", 8, [8, 0]),
            ("set +o pipefail; IFS=; (exit 4) | (exit 5)", "", 5, [4, 5]),
            ("IFS=$'\\n'; (exit 4) | (exit 5)", "", 5, [4, 5]),
            ("set -x; true", "+ true\n+ printf '%s:%s\\n' M 0", 0, [0]),
        ]
        commands = [{"command": case[0]} for case in cases] + [{"command": "sleep 5 | cat", "timeout_sec": 0.5}]
        plain = tempfile.NamedTemporaryFile("w", suffix="-bash", delete=False)
        self.addCleanup(os.unlink, plain.name)
        with plain:
            plain.write("#!/bin/sh\nexec %s\n" % shutil.which("bash"))
        os.chmod(plain.name, 0o755)
        for shell in filter(None, (shutil.which("leash"), plain.name)):
            got = self.pipe_codes(shell, commands)
            for (command, body, code, codes), one in zip(cases, got):
                with self.subTest(shell=os.path.basename(shell), command=command):
                    self.assertEqual(one[1:], (code, codes))
                    if body is not None:
                        self.assertEqual(re.sub(r"__OMP_LUIN_\w+__", "M", one[0]), body)
            self.assertEqual(got[-1][1:], (124, None))

    def test_a_shell_without_pipe_codes_works_as_before(self):
        got = self.pipe_codes(LUIN_SHELL_BIN, [{"command": "echo hi | false"}, {"command": "false | echo hi"}])
        self.assertEqual(got, [("", 1, None), ("hi", 0, None)])

    def test_luin_shell_image_and_syntax_recovery(self):
        script = [
            {"command": "export LUIN_KEEP=ok\nmkdir -p saved\ncd saved\nmkfn() { printf 'fn:%s\\n' \"$1\"; }\n,(define luin_keep 7)"},
            {"command": "image ../dot.png"},
            {"command": "echo \"unterminated", "timeout_sec": 30},
            {"command": "echo closed\nprintf '%s|%s\\n' \"$LUIN_KEEP\" \"$(pwd)\"\nmkfn yes\n,(+ luin_keep 1)"},
            {"command": "image ../missing.png"},
            {"command": "image ../bad.txt"},
        ]
        steps = [("bash", item) for item in script]
        tmp, work, model, results = self.run_session("luin-shell", steps, env_extra={"OMP_REPL_MODE_LANG": "luin-shell", "OMP_REPL_SHELL_BIN": LUIN_SHELL_BIN}, cwd_files={"dot.png": PNG, "bad.txt": b"not an image"})
        self.assertEqual(len(results), len(script))
        self.assert_single_bash_only(model)
        self.assertTrue(results[0]["details"]["ok"])
        self.assert_image_content(results[1])
        self.assertEqual(body_of(results[1]).strip(), "")
        self.assertFalse(results[2]["details"]["ok"])
        self.assertFalse(results[2]["details"]["timed_out"])
        self.assertLess(results[2]["details"]["duration_ms"], 1000)
        self.assertIn("unterminated", body_of(results[2]).lower())
        body3 = body_of(results[3]).strip().splitlines()
        self.assertIn("closed", body3)
        self.assertIn("ok|" + os.path.join(work, "saved"), body3)
        self.assertIn("fn:yes", body3)
        self.assertIn("8", body3)
        self.assertFalse(results[4]["details"]["ok"])
        self.assertIn("not accessible", body_of(results[4]))
        self.assertFalse(results[5]["details"]["ok"])
        self.assertIn("unsupported image type", body_of(results[5]))

    @unittest.skipUnless(os.path.isfile(LUIN_SHELL_BIN), "needs luin-shell")
    def test_luin_shell_alias_and_bin_override(self):
        helper_tmp = tempfile.mkdtemp(prefix="omp-repl-luinbin-")
        self.addCleanup(shutil.rmtree, helper_tmp, True)
        log = os.path.join(helper_tmp, "invoked.txt")
        wrapper = os.path.join(helper_tmp, "my-luin-shell")
        with open(wrapper, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\nprintf '%s\\n' \"$*\" > {shlex.quote(log)}\nexec {shlex.quote(LUIN_SHELL_BIN)} \"$@\"\n")
        os.chmod(wrapper, 0o755)
        tmp, work, model, results = self.run_session("luin", [("bash", {"command": "echo alias-ok"})], env_extra={"OMP_REPL_MODE_LANG": "luin", "OMP_REPL_LUIN_SHELL_BIN": wrapper})
        self.assertEqual(len(results), 1)
        self.assert_single_bash_only(model)
        self.assertEqual(body_of(results[0]).strip(), "alias-ok")
        with open(log, encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), "--repl")

    def test_default_omp_untouched(self):
        tmp = tempfile.mkdtemp(prefix="omp-plain-")
        self.addCleanup(shutil.rmtree, tmp, True)
        model = ScriptedModel([])
        self.addCleanup(model.close)
        prepare_session(tmp, model)
        argv = [OMP, "-p", "--no-session", "--mode", "json", "--no-extensions", "--model", "fake/fake-1", "--no-lsp", "hi"]
        proc, _ = run_json(argv, isolated_env(tmp), os.path.join(tmp, "work"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        agent_lists = [names for names in model.tool_lists if names]
        self.assertTrue(agent_lists)
        self.assertIn("read", agent_lists[0])
        self.assertIn("bash", agent_lists[0])
        self.assertIn("edit", agent_lists[0])
        self.assertIn("eval", agent_lists[0])
        self.assertNotEqual(agent_lists[0], ["py"])

    def test_inline_limit_default_cap(self):
        steps = [("py", {"code": "for i in range(400): print('y' * 30)"})]
        _, _, _, default_results = self.run_session("py", steps)
        default_receipt = receipt_of(default_results[0])
        self.assertTrue(default_receipt.get("spill_path"), default_receipt)
        self.assertLessEqual(len(default_results[0]["content"][0]["text"].encode()), 9216)


if __name__ == "__main__":
    unittest.main(verbosity=2)
