import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUN = shutil.which("bun")
OMP = shutil.which("omp")


class LuinShellExtensionTests(unittest.TestCase):
    @unittest.skipUnless(BUN, "needs bun")
    def test_bun_transpile(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = subprocess.run(
                [BUN, "build", os.path.join(ROOT, "omp", "luin-shell.ts"), "--target=bun", "--outfile", os.path.join(tmp, "out.js")],
                cwd=ROOT, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertTrue(os.path.getsize(os.path.join(tmp, "out.js")) > 0)

    @unittest.skipUnless(BUN, "needs bun")
    def test_bun_test_suite(self):
        env = os.environ.copy()
        for key in ("OMP_BOT_STATE", "OMP_BOT_NAME", "OMP_BOARD_SOCK", "OMP_BOARD_TOKEN"):
            env.pop(key, None)
        out = subprocess.run(
            [BUN, "test", os.path.join("tests", "luin_shell_ext.test.ts")],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("pass", out.stdout + out.stderr)

    def test_launcher_flags_and_forwarding(self):
        launcher = os.path.join(ROOT, "bin", "omp-luin-shell")
        self.assertTrue(os.access(launcher, os.X_OK))
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "args.json")
            fake = os.path.join(tmp, "fake-omp")
            with open(fake, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\npython3 -c 'import json,sys; open(sys.argv[1], \"w\").write(json.dumps(sys.argv[2:]))' " + log + ' "$@"\n')
            os.chmod(fake, 0o755)
            extdir = os.path.join(tmp, "ext")
            os.makedirs(extdir)
            for name in ("crest-auth.ts", "crest-reroute.ts"):
                with open(os.path.join(extdir, name), "w", encoding="utf-8") as fh:
                    fh.write("export default function() {}\n")
            env = os.environ.copy()
            env["OMP_BIN"] = fake
            env["OMP_EXT_DIR"] = extdir
            out = subprocess.run([launcher, "--model", "test", "hello"], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(out.returncode, 0, out.stderr)
            with open(log, encoding="utf-8") as fh:
                args = json.load(fh)
            self.assertEqual(args[0], "--tools")
            self.assertEqual(args[1], "")
            self.assertIn("--no-extensions", args)
            self.assertIn("--no-lsp", args)
            self.assertIn(os.path.join(ROOT, "omp", "luin-shell.ts"), args)
            self.assertIn(os.path.join(extdir, "crest-auth.ts"), args)
            self.assertIn(os.path.join(extdir, "crest-reroute.ts"), args)
            self.assertEqual(args[-3:], ["--model", "test", "hello"])

    @unittest.skipUnless(BUN and OMP, "needs bun and omp")
    def test_schema_overhead_benchmark(self):
        script = r"""
const { default: ext } = await import("./omp/luin-shell.ts");
const pi = { tools: {}, handlers: {}, registerTool(t) { this.tools[t.name] = t; }, on(e, h) { this.handlers[e] = h; }, setLabel() {} };
ext(pi);
const tool = pi.tools.luin_shell;
const single = JSON.stringify({ name: tool.name, description: tool.description, parameters: tool.parameters });
const cheat = pi.handlers.before_agent_start({ systemPrompt: [] }).systemPrompt.at(-1);
console.log(JSON.stringify({ single, single_bytes: Buffer.byteLength(single), tool_count: Object.keys(pi.tools).length, cheat_bytes: Buffer.byteLength(cheat), cheat }));
"""
        out = subprocess.run([BUN, "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        single_info = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(single_info["tool_count"], 1)
        self.assertLess(single_info["single_bytes"], 2000)

        extra_tools = [
            {
                "name": "web_fetch",
                "description": "Fetch one URL (or a batch) as clean markdown; use when you have a specific URL to read.",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["url"],
                    "properties": {
                        "url": {"type": "string", "description": "URL to fetch."},
                        "max_chars": {"type": "integer", "description": "Maximum output characters."},
                        "selector": {"type": "string", "description": "CSS selector to scope extraction."},
                        "links": {"type": "boolean", "description": "Include extracted links."},
                    },
                },
            },
            {
                "name": "browser",
                "description": "Drive real browser tabs: open, click, type, screenshot, and inspect page state.",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["action"],
                    "properties": {
                        "action": {"type": "string", "enum": ["open", "click", "type", "screenshot", "targets"]},
                        "name": {"type": "string"},
                        "url": {"type": "string"},
                        "selector": {"type": "string"},
                        "text": {"type": "string"},
                    },
                },
            },
            {
                "name": "board_post",
                "description": "Append to the shared coordination board; `to` wakes up to 3 bots.",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["topic", "body"],
                    "properties": {
                        "topic": {"type": "string", "description": "Board topic."},
                        "body": {"type": "string", "description": "Post body."},
                        "to": {"type": "array", "items": {"type": "string"}, "description": "Bots to wake."},
                        "reply_to": {"type": "string", "description": "Post id to reply to."},
                    },
                },
            },
        ]

        def exact_tokens(text):
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as tf:
                tf.write(text)
                path = tf.name
            try:
                res = subprocess.run([OMP, "toks", path, "--json"], capture_output=True, text=True, timeout=60)
                self.assertEqual(res.returncode, 0, res.stderr)
                data = json.loads(res.stdout)
                return {row["name"]: row["tokens"] for row in data.get("encodings", [])}
            finally:
                os.unlink(path)

        with tempfile.TemporaryDirectory() as agent_dir:
            env = os.environ.copy()
            env["PI_CODING_AGENT_DIR"] = agent_dir
            dump = subprocess.run(
                [OMP, "render-system", "--tool-prompts", "--no-project", "--no-skills", "--no-rules"],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(dump.returncode, 0, dump.stderr)
            dump_text = dump.stdout
        builtin_count = len([line for line in dump_text.splitlines() if line.startswith("# Tool: ")])
        self.assertGreaterEqual(builtin_count, 13)
        needed = max(0, 16 - builtin_count)
        extras = extra_tools[:needed]
        combined = dump_text
        if extras:
            combined = combined + "\n" + "\n".join(json.dumps(entry, separators=(",", ":")) for entry in extras)
        multi_bytes = len(combined.encode("utf-8"))

        single_tokens_exact = exact_tokens(single_info["single"])
        multi_tokens_exact = exact_tokens(combined)
        cheat_tokens_exact = exact_tokens(single_info["cheat"])
        single_tokens = single_tokens_exact.get("o200k_base")
        multi_tokens = multi_tokens_exact.get("o200k_base")
        reduction = 100.0 * (1.0 - single_info["single_bytes"] / multi_bytes)
        token_reduction = 100.0 * (1.0 - single_tokens / multi_tokens)
        report = {
            "single_tool_bytes": single_info["single_bytes"],
            "single_tool_tokens_o200k": single_tokens,
            "single_tool_tokens_claude_v3": single_tokens_exact.get("claude-v3"),
            "typical_16_tool_bytes": multi_bytes,
            "typical_16_tool_tools": builtin_count + len(extras),
            "typical_16_tool_tokens_o200k": multi_tokens,
            "typical_16_tool_tokens_claude_v3": multi_tokens_exact.get("claude-v3"),
            "byte_reduction_pct": round(reduction, 2),
            "token_reduction_pct": round(token_reduction, 2),
            "cheat_sheet_bytes": single_info["cheat_bytes"],
            "cheat_sheet_tokens_o200k": cheat_tokens_exact.get("o200k_base"),
            "cheat_sheet_tokens_claude_v3": cheat_tokens_exact.get("claude-v3"),
        }
        print("SCHEMA_BENCHMARK", json.dumps(report, sort_keys=True))
        self.assertEqual(report["typical_16_tool_tools"], 16)
        self.assertGreater(reduction, 80.0)
        self.assertGreater(token_reduction, 80.0)
        self.assertLess(report["cheat_sheet_tokens_o200k"], 180)
        self.assertLess(report["cheat_sheet_tokens_claude_v3"], 180)

if __name__ == "__main__":
    unittest.main()
