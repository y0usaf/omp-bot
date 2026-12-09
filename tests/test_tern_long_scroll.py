import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import live_guard  # noqa: F401
from test_tern_side_mark import OMP, ROOT, TERN, FakeModel, Serve

ROSTER = [
    {"name": "Lloyd", "tint": "#00ffff", "cwd": "~", "avatar": {"shape": "whale", "shading": True}},
    {"name": "CU-Bot", "tint": "#ffff00", "cwd": "~", "avatar": {"shape": "star", "shading": False}},
    {"name": "CU-Security-Bot", "tint": "purple", "cwd": "~", "avatar": {"shape": "hex"}},
    {"name": "baobot", "tint": "green", "cwd": "~", "avatar": {"shape": "blob"}},
    {"name": "Regal", "tint": "blue", "cwd": "~", "avatar": {"shape": "squircle"}},
    {"name": "Wren", "tint": "red", "cwd": "~", "avatar": {"shape": "pebble"}},
    {"name": "Sweep", "tint": "pink", "cwd": "~", "avatar": {"shape": "wedge"}},
    {"name": "Dash", "tint": "red", "cwd": "~", "avatar": {"shape": "teardrop"}},
    {"name": "Foundry", "tint": "red", "cwd": "~", "avatar": {"shape": "tablet"}},
    {"name": "Robert", "tint": "teal", "cwd": "~", "avatar": {"shape": "octopus"}},
]


class Ctl:
    def __init__(self, path):
        self.s = socket.socket(socket.AF_UNIX)
        self.s.connect(path)
        self.s.settimeout(120)
        self.buf = b""

    def send(self, cmd):
        self.s.sendall(cmd.encode() + b"\n")

    def recv(self):
        while b"\n" not in self.buf:
            d = self.s.recv(1 << 22)
            if not d:
                raise EOFError("tern control socket closed")
            self.buf += d
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def __call__(self, cmd, check=True):
        self.send(cmd)
        r = self.recv()
        if check and not r.get("ok"):
            raise RuntimeError(cmd + ": " + json.dumps(r)[:400])
        return r

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def long_transcript(path, turns=12, heavy_tools=80):
    ts = "2026-12-08T12:00:00.000Z"
    usage = {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 2, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}}
    rows = [{"type": "session", "version": 3, "id": "0", "timestamp": ts, "cwd": "/"}]

    def add(msg):
        rows.append({"type": "message", "id": "%08x" % len(rows), "parentId": rows[-1].get("id") if len(rows) > 1 else None, "timestamp": ts, "message": msg})

    def said(content, stop="stop"):
        return {"role": "assistant", "content": content, "api": "openai-completions", "provider": "fake", "model": "fake-1", "usage": usage, "stopReason": stop, "timestamp": 1796731200000}

    code_out = "\n".join("  line %02d: const value_%d = compute(%d, 'ok'); // status verified" % (j, j, j * 3) for j in range(18))
    for i in range(turns):
        add({"role": "user", "content": [{"type": "text", "text": "Turn %d: inspect the deployment logs and summarise any regressions." % i}], "timestamp": 1796731200000})
        n_tools = heavy_tools if i == turns - 2 else 3
        for t in range(n_tools):
            call = "call_%d_%d" % (i, t)
            add(said([
                {"type": "thinking", "thinking": "Checking tool %d of turn %d." % (t, i)},
                {"type": "toolCall", "id": call, "name": "bash", "arguments": {"command": "cat /var/log/service-%d-%d.log" % (i, t)}},
            ], "toolUse"))
            add({"role": "toolResult", "toolCallId": call, "toolName": "bash", "content": [{"type": "text", "text": "```ts\n" + code_out + "\n```"}], "isError": False, "timestamp": 1796731200000})
        body = "\n\n".join([
            "Summary for turn %d: all %d checks completed cleanly." % (i, n_tools),
            "- Service latency held steady across all shards.",
            "- No hidden tool call bodies should inflate the DOM while scrolling.",
            "```sh\ntern inspect --json | jq '.panes | length'\n```",
        ] * (4 if i == turns - 2 else 1))
        add(said([{"type": "text", "text": body}]))
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def reap_base(base):
    needle = base.encode()
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as fh:
                cmd = fh.read()
            with open("/proc/%s/environ" % pid, "rb") as fh:
                envb = fh.read()
            if needle in cmd or needle in envb:
                os.kill(int(pid), 9)
        except OSError:
            pass


@unittest.skipUnless(TERN and OMP, "tern or omp is not on PATH")
class LongChatScrollTest(unittest.TestCase):
    def test_long_chat_scroll_keeps_dom_small_and_style_fast(self):
        target = os.environ.get("OMP_BOT_TEST_ROOT") or ROOT
        base = tempfile.mkdtemp(prefix="omp-long-scroll-")
        fixtures = os.path.join(base, "fx/plugins/fixtures")
        os.makedirs(fixtures, exist_ok=True)
        os.symlink(os.path.join(target, "tern"), os.path.join(fixtures, "omp-bot"))
        home = os.path.join(base, "home")
        agent = os.path.join(home, ".omp/agent")
        os.makedirs(agent, exist_ok=True)
        model = FakeModel()
        serve = None
        ctl = None
        try:
            with open(os.path.join(agent, "models.yml"), "w", encoding="utf-8") as fh:
                fh.write(
                    "providers:\n  fake:\n    baseUrl: http://127.0.0.1:%d/v1\n    apiKey: fake\n    api: openai-completions\n"
                    "    models:\n      - id: fake-1\n        name: Fake\n        contextWindow: 2000000\n        maxTokens: 32000\n        input: [text]\n"
                    % model.server_address[1]
                )
            with open(os.path.join(agent, "config.yml"), "w", encoding="utf-8") as fh:
                json.dump({
                    "setupVersion": 3,
                    "startup": {"checkUpdate": False, "quiet": True, "setupWizard": False},
                    "display": {"hideToolActivity": True},
                    "hideThinkingBlock": True,
                    "advisor": {"enabled": False},
                    "lsp": {"enabled": False},
                    "recap": {"enabled": False},
                    "todo": {"enabled": False},
                }, fh)
            session = os.path.join(base, "cubot.jsonl")
            long_transcript(session)
            bot_sh = os.path.join(base, "cubot.sh")
            with open(bot_sh, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/bin/sh\nexport HOME=%s OMP_BOT_NAME=CU-Bot OMP_BOT_TINT='#ffff00' OMP_BOT_STATE=%s "
                    "XDG_STATE_HOME=%s/xdg/state XDG_CONFIG_HOME=%s/xdg/config XDG_DATA_HOME=%s/xdg/data XDG_CACHE_HOME=%s/xdg/cache\n"
                    "printf '\\033]2;CU-Bot\\a'\ncd \"$HOME\"\n"
                    "exec %s -e %s/omp/omp-bot.ts --config %s/omp/demo.yml --restore %s --model fake/fake-1\n"
                    % (home, os.path.join(base, "state"), base, base, base, base, OMP, target, target, session)
                )
            os.chmod(bot_sh, 0o755)
            serve = Serve(base, fixtures=fixtures, env={"HOME": home})
            with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
                json.dump(ROSTER, fh)
            ctl = Ctl(serve.sock)
            for cmd in ("plugins fixtures", "size 1440 900", "layout dock", "tabs vertical", "tabs autohide off", "rename CU-Bot", "run " + bot_sh):
                ctl(cmd)
            deadline = time.time() + 90
            while time.time() < deadline:
                r = ctl("tree .sf-editor", check=False)
                if r.get("ok") and r.get("nodes"):
                    break
                ctl("wait 100")
                time.sleep(0.2)
            else:
                self.fail("the long bot chat never showed its composer")
            links = os.path.join(base, "cfg/plugins")
            last, steady, deadline = None, 0, time.time() + 45
            while steady < 4 and time.time() < deadline:
                ctl("wait 250")
                time.sleep(0.1)
                have = sorted(e[:-5] for e in os.listdir(links) if e.startswith("omp-bot-remote") and e.endswith(".path"))
                steady = steady + 1 if have and have == last else 0
                last = have
            for name in (last or []):
                dst = os.path.join(fixtures, name)
                if not os.path.exists(dst):
                    with open(os.path.join(links, name + ".path"), encoding="utf-8") as fh:
                        os.symlink(fh.read().strip(), dst)
            if last:
                ctl("plugins fixtures")
                ctl("wait 250")
            for _ in range(4):
                ctl("wait 250")
                time.sleep(0.1)

            sheets = {s["name"]: s["rules"] for s in ctl("css")["sheets"] if "omp-bot" in s["name"]}
            avatars_rules = next((v for k, v in sheets.items() if k.endswith(":avatars")), 0)

            ctl("move 720 400")
            ctl("perf on")
            ctl("perf reset")
            ctl("perf mark")
            peak_nodes = ctl("stats").get("nodes", 0)
            for i in range(120):
                dy = -120 if i < 60 else 120
                ctl("wheel 0 %d" % dy)
                ctl("wait 17")
                if i % 6 == 0:
                    peak_nodes = max(peak_nodes, ctl("stats").get("nodes", 0))
            perf = ctl("perf since")
            style95 = (perf.get("style") or {}).get("p95") or 0.0
            cpu95 = (perf.get("cpu") or {}).get("p95") or 0.0
            sys.stderr.write(
                "\nlong-scroll: peak_nodes=%d avatars_rules=%d style95=%.3fms cpu95=%.3fms\n"
                % (peak_nodes, avatars_rules, style95, cpu95)
            )
            self.assertLess(peak_nodes, 5500, "long chat scroll exploded DOM to %d nodes (hidden tool bodies built?)" % peak_nodes)
            self.assertLess(avatars_rules, 300, "omp-bot:avatars has %d rules (expected < 300)" % avatars_rules)
            self.assertLess(style95, 5.0, "long chat scroll style p95 was %.2f ms (limit 5.0 ms)" % style95)
        finally:
            if ctl:
                ctl.close()
            if serve:
                serve.close()
            model.shutdown()
            reap_base(base)
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
