import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_tern_board_mention as mention
from test_tern_board_mention import SAID, Board, BoardModelHandler, phone_fixtures
from test_tern_side_mark import OMP, TERN, FakeModel, Serve

DESKTOP = ("1440", "900", "2")
PHONE = ("390", "844", "3")


@unittest.skipUnless(TERN and OMP, "tern or omp is not on PATH")
class BoardRowEdgesTest(unittest.TestCase):
    start = mention.BoardMentionTest.start
    one = mention.BoardMentionTest.one
    toggle = mention.BoardMentionTest.toggle

    def edges(self, serve):
        return {name: (round(r[0], 2), round(r[0] + r[2], 2)) for name, r in ((name, self.one(serve, card)["rect"]) for name, card in SAID.items())}

    def steady(self, serve, where):
        shut = self.edges(serve)
        for card in SAID.values():
            self.toggle(serve, card, True)
        opened = self.edges(serve)
        if os.environ.get("BUBBLE_SHOTS"):
            print(where, "collapsed", shut, "opened", opened, flush=True)
        for name in SAID:
            for side, a, b in zip(("left", "right"), shut[name], opened[name]):
                self.assertLessEqual(abs(a - b), 1, "%s's mention moves its %s edge from %s to %s when opened on %s" % (name, side, a, b, where))

    def test_an_opened_mention_keeps_its_row_edges_on_desktop(self):
        base = tempfile.mkdtemp(prefix="omp-board-row-edges-")
        board = Board(base)
        model = FakeModel(BoardModelHandler)
        serve = Serve(base)
        try:
            self.start(base, board, model, serve, *DESKTOP)
            self.steady(serve, "desktop")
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
