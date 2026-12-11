import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import live_guard  # noqa: F401
from test_tern_long_scroll import ROSTER, Ctl, long_transcript, reap_base
from test_tern_side_mark import OMP, ROOT, TERN, FakeModel, Serve

MARK = ".sf-col[data-role^='omp.bot.mark.live/']"


def shown(ctl, sel):
    return [e["rect"] for e in ctl("dump " + sel)["elements"] if e.get("visible")]


@unittest.skipUnless(TERN and OMP, "tern or omp is not on PATH")
class JumpPillTest(unittest.TestCase):
    def test_jump_pill_sits_bottom_left_above_the_bot_mark(self):
        base = tempfile.mkdtemp(prefix="omp-jump-pill-")
        fixtures = os.path.join(base, "fx/plugins/fixtures")
        os.makedirs(fixtures, exist_ok=True)
        os.symlink(os.path.join(ROOT, "tern"), os.path.join(fixtures, "omp-bot"))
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
                    "advisor": {"enabled": False},
                    "lsp": {"enabled": False},
                    "recap": {"enabled": False},
                    "todo": {"enabled": False},
                }, fh)
            session = os.path.join(base, "cubot.jsonl")
            long_transcript(session, turns=6, heavy_tools=3)
            bot_sh = os.path.join(base, "cubot.sh")
            with open(bot_sh, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/bin/sh\nexport HOME=%s OMP_BOT_NAME=CU-Bot OMP_BOT_TINT='#ffff00' OMP_BOT_STATE=%s "
                    "XDG_STATE_HOME=%s/xdg/state XDG_CONFIG_HOME=%s/xdg/config XDG_DATA_HOME=%s/xdg/data XDG_CACHE_HOME=%s/xdg/cache\n"
                    "printf '\\033]2;CU-Bot\\a'\ncd \"$HOME\"\n"
                    "exec %s -e %s/omp/omp-bot.ts --config %s/omp/demo.yml --restore %s --model fake/fake-1\n"
                    % (home, os.path.join(base, "state"), base, base, base, base, OMP, ROOT, ROOT, session)
                )
            os.chmod(bot_sh, 0o755)
            serve = Serve(base, fixtures=fixtures, env={"HOME": home})
            with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
                json.dump(ROSTER, fh)
            ctl = Ctl(serve.sock)
            for cmd in ("plugins fixtures", "size 1440 900", "layout dock", "tabs vertical", "tabs autohide off", "rename CU-Bot", "run " + bot_sh):
                ctl(cmd)
            deadline = time.time() + 90
            while not shown(ctl, MARK):
                if time.time() > deadline:
                    self.fail("the bot chat never showed its mark")
                ctl("wait 100")
                time.sleep(0.2)
            ctl("move 720 300")
            deadline = time.time() + 30
            while not shown(ctl, ".tv-back"):
                if time.time() > deadline:
                    self.fail("scrolling up never showed the jump pill")
                ctl("wheel 0 -120")
                ctl("wait 50")
            for _ in range(4):
                ctl("wait 250")
            pill = shown(ctl, ".tv-back")[0]
            mark = shown(ctl, MARK)[-1]
            dock = shown(ctl, ".tv-dock")[-1]
            editor = shown(ctl, "[data-role^='omp.editor']")[-1]
            main = shown(ctl, ".sf-chat-reader.sf-main")[-1]
            edge = main[0] + max(16, (main[2] - 880) / 2)
            tile_top = mark[1] + mark[3] / 4
            sys.stderr.write("\njump-pill: pill=%s mark=%s tile_top=%.1f content_left=%.1f dock=%s editor=%s\n" % (pill, mark, tile_top, edge, dock, editor))
            self.assertLessEqual(abs(pill[0] - edge), 2, "the jump pill's left edge %.1f is not on the transcript's left edge %.1f" % (pill[0], edge))
            self.assertLessEqual(abs(pill[0] - (mark[0] + mark[2] / 4)), 4, "the jump pill does not line up with the bot mark")
            self.assertLessEqual(pill[1] + pill[3], tile_top, "the jump pill overlaps the bot mark")
            self.assertLessEqual(pill[1] + pill[3], dock[1], "the jump pill overlaps the dock")
            self.assertLessEqual(pill[1] + pill[3], editor[1], "the jump pill overlaps the composer")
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
