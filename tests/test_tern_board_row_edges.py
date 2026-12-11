import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_tern_board_mention as mention
from test_tern_board_mention import SAID, Board, BoardModelHandler, phone_fixtures
from test_tern_side_mark import OMP, TERN, FakeModel, Serve

DESKTOP = ("1093", "718", "1")
PHONE = ("390", "844", "3")
REPLY_SKIN = """
.tv-block > .sf-chat-reader.sf-main {
    --carly-col: 645px;
    --rd-measure: var(--carly-col);
    --carly-bubble: min(82%, 560px);
}
.tv-block > .sf-chat-reader.sf-main > [data-role^='omp.assistant'] {
    align-self: flex-start;
    width: auto;
    max-width: var(--carly-bubble);
    margin-inline: max(0px, calc((100% - var(--carly-col)) / 2)) auto;
}
"""


class LongReplyModel(BoardModelHandler):
    def complete(self, delta, finish="stop"):
        if delta.get("content") == "All set." and not self.server.short_reply:
            delta["content"] = "An ordinary reply with enough text to reach the bubble width limit. " * 4
        super().complete(delta, finish)


@unittest.skipUnless(TERN and OMP, "tern or omp is not on PATH")
class BoardRowEdgesTest(unittest.TestCase):
    start = mention.BoardMentionTest.start
    one = mention.BoardMentionTest.one
    toggle = mention.BoardMentionTest.toggle

    def edges(self, serve):
        return {name: (round(r[0], 2), round(r[0] + r[2], 2)) for name, r in ((name, self.one(serve, card)["rect"]) for name, card in SAID.items())}

    def steady(self, serve, where, reply=None):
        shut = self.edges(serve)
        for card in SAID.values():
            self.toggle(serve, card, True)
        opened = self.edges(serve)
        if os.environ.get("BUBBLE_SHOTS"):
            print(where, "collapsed", shut, "opened", opened, flush=True)
        for name in SAID:
            for side, a, b in zip(("left", "right"), shut[name], opened[name]):
                self.assertLessEqual(abs(a - b), 1, "%s's mention moves its %s edge from %s to %s when opened on %s" % (name, side, a, b, where))
            if reply is not None:
                for state, edges in (("collapsed", shut), ("opened", opened)):
                    for side, actual, expected in zip(("left", "right"), edges[name], reply):
                        self.assertAlmostEqual(actual, expected, delta=1, msg=f"{name}'s {state} {side} edge on {where} does not match the reply bubble")

    def test_an_opened_mention_keeps_its_row_edges_on_desktop(self):
        base = tempfile.mkdtemp(prefix="omp-board-row-edges-")
        board = Board(base)
        model = FakeModel(LongReplyModel)
        model.short_reply = False
        serve = Serve(base)
        try:
            self.start(base, board, model, serve, *DESKTOP)
            skin = os.path.join(base, "reply.css")
            with open(skin, "w", encoding="utf-8") as fh:
                fh.write(REPLY_SKIN)
            for cmd in (("layout", "dock"), ("tabs", "vertical"), ("css", "reply-skin", skin), ("wait", "400")):
                serve.ctl(*cmd)
            x, _, w, _ = self.one(serve, mention.REPLY)["rect"]
            self.steady(serve, "desktop", (x, x + w))
            model.short_reply = True
            for cmd in (("click", "textarea.tv-input"), ("type", '"Short reply, please"'), ("key", "Enter")):
                serve.ctl(*cmd)
            for _ in range(80):
                replies = serve.ctl("dump", mention.REPLY)["elements"]
                if len(replies) == 2:
                    break
                time.sleep(0.25)
            self.assertEqual(len(replies), 2, "the short reply never arrived")
            short_x, _, short_w, _ = replies[-1]["rect"]
            self.assertAlmostEqual(short_x, x, delta=1)
            self.assertLess(short_w, w / 2)
        finally:
            serve.close()
            model.shutdown()
            model.server_close()
            board.close()
            shutil.rmtree(base, ignore_errors=True)

    def test_an_opened_mention_keeps_its_row_edges_on_a_phone(self):
        root = tempfile.mkdtemp(prefix="omp-board-row-edges-phone-")
        base = os.path.join(root, "phone")
        os.makedirs(base)
        board = Board(base)
        model = FakeModel(BoardModelHandler)
        serve = None
        try:
            serve = Serve(base, phone_fixtures(root))
            self.start(base, board, model, serve, *PHONE)
            serve.ctl("phone", "on")
            serve.ctl("wait", "1000")
            self.assertTrue(serve.wait_for_sheet("plugin:local:omp-bot-remote:styles"), "the phone styles did not load")
            self.steady(serve, "a phone")
        finally:
            if serve:
                serve.close()
            model.shutdown()
            model.server_close()
            board.close()
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
