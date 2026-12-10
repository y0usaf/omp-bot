import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_tern_side_mark as side
from test_tern_side_mark import OMP, ROOT, TERN, Serve

CYAN = (0, 255, 255)
LLOYD = [{"name": "Lloyd", "tint": "#00ffff", "cwd": "~", "avatar": {"shape": "whale", "shading": True}}]
ROLES = {
    "box": "[data-role^='omp.editor']",
    "send": "[data-role='omp.composer.send']",
    "cost": "[data-role='omp.composer.bar'] [title^='Session cost']",
    "pct": "[data-role^='omp.editor'] .sf-mt-lbl",
    "limit": "[data-role^='omp.editor'] .sf-mt-total",
    "folder": "[data-role^='omp.editor'] .sf-place",
    "leaf": "[data-role^='omp.editor'] .sf-place-leaf",
}


class CostlyHandler(side.FakeModelHandler):
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        said = json.dumps([m.get("content") for m in req.get("messages", []) if m.get("role") == "user"][-1:])
        guess = "composer-prediction" in said
        events = [{"choices": [{"index": 0, "delta": d, "finish_reason": None if d else "stop"}]} for d in ({"role": "assistant", "content": "NO_PREDICTION" if guess else "All set."}, {})]
        if req.get("tools") and not guess:
            events.append({"choices": [], "usage": {"prompt_tokens": 60000, "completion_tokens": 0, "total_tokens": 60000}})
        body = "".join("data: " + json.dumps(dict(e, id="c1", object="chat.completion.chunk", created=0, model="fake-1")) + "\n\n" for e in events)
        self.send("text/event-stream", (body + "data: [DONE]\n\n").encode())


class CostlyModel(ThreadingHTTPServer):
    def __init__(self):
        self.gate = threading.Event()
        self.gate.set()
        super().__init__(("127.0.0.1", 0), CostlyHandler)
        threading.Thread(target=self.serve_forever, daemon=True).start()


def phone_packages(base):
    serve = Serve(base)
    with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
        json.dump(LLOYD, fh)
    data = os.path.join(base, "cfg/plugin-data/omp-bot")
    try:
        for cmd in (("plugins", "fixtures"), ("size", "390", "844"), ("rename", "Lloyd"), ("run", serve.work)):
            serve.ctl(*cmd)
        for _ in range(40):
            if any(name.startswith("omp-bot-remote-") for name in os.listdir(os.path.join(base, "cfg/plugins"))):
                break
            serve.ctl("wait", "250")
    finally:
        serve.close()
    packages = {"omp-bot": os.path.join(ROOT, "tern")}
    for name in os.listdir(data):
        if name.startswith("remote"):
            packages["omp-bot-" + name] = os.path.join(data, name)
    return packages


def costly_bot(base, model):
    bot = side.PhoneMarkTest().omp_bot(base, model)
    models = os.path.join(base, "home/.omp/agent/models.yml")
    with open(models, encoding="utf-8") as fh:
        text = fh.read()
    with open(models, "w", encoding="utf-8") as fh:
        fh.write(text.replace("name: Fake", "name: Opus 5.5").replace("contextWindow: 128000", "contextWindow: 1000000").replace("input: [text]", "input: [text]\n        cost: {input: 5089.75, output: 0, cacheRead: 0, cacheWrite: 0}"))
    deep = os.path.join(base, "home/y0usaf/dev")
    os.makedirs(deep)
    with open(bot, encoding="utf-8") as fh:
        text = fh.read()
    with open(bot, "w", encoding="utf-8") as fh:
        fh.write(text.replace('cd "$HOME"', 'cd "%s"' % deep).replace("OMP_BOT_TINT=red", "OMP_BOT_TINT='#00ffff'"))
    return bot


def bot_paint(png, region, scale):
    width, height, bpp, rows = side.read_png(png)
    x0, y0, x1, y1 = [round(v * scale) for v in region]
    xs, ys = [], []
    for j in range(max(0, y0), min(height, y1)):
        line = rows[j]
        for i in range(max(0, x0), min(width, x1)):
            if sum(abs(line[i * bpp + k] - CYAN[k]) for k in range(3)) < 60:
                xs.append(i)
                ys.append(j)
    if not xs:
        return None
    return [min(xs) / scale, min(ys) / scale, (max(xs) - min(xs) + 1) / scale, (max(ys) - min(ys) + 1) / scale]


def inside(r, box, pad=0):
    return r[0] >= box[0] + pad and r[1] >= box[1] + pad and r[0] + r[2] <= box[0] + box[2] - pad and r[1] + r[3] <= box[1] + box[3] - pad


def overlap(a, b):
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


@unittest.skipUnless(TERN and OMP, "tern or omp is not on PATH")
class PhoneComposerTest(unittest.TestCase):
    def composer(self, base, packages, model, width, theme):
        os.makedirs(os.path.join(base, "home"))
        os.makedirs(os.path.join(base, "nothing"))
        serve = Serve(base, os.path.join(base, "nothing"), env={"HOME": os.path.join(base, "home"), "SHELL": shutil.which("bash") or "/bin/sh"})
        with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
            json.dump(LLOYD, fh)
        try:
            for pid, path in packages.items():
                with open(os.path.join(base, "cfg/plugins", pid + ".path"), "w", encoding="utf-8") as fh:
                    fh.write(path + "\n")
            phone = side.PhoneMarkTest()
            for cmd in (("size", str(width), "844"), ("appearance", theme), ("phone", "no-host"), ("remote", "loopback", "me@devbox"), ("remote", "wait"), ("phone", "on"), ("run", costly_bot(base, model))):
                serve.ctl(*cmd)
            self.assertTrue(phone.wait_for(serve, "textarea.tv-input"), "the phone never showed the bot's chat")
            for cmd in (("rename", "Lloyd"), ("click", "textarea.tv-input"), ("type", '"hello there, please answer"'), ("key", "Enter")):
                serve.ctl(*cmd)
            self.assertTrue(phone.wait_for(serve, "[data-role^='omp.bot.mark.live/Lloyd/'][data-role$='/finished']"), "the phone never finished the bot's turn")
            self.assertTrue(phone.wait_for(serve, ROLES["cost"]), "the composer never showed the session cost")
            serve.ctl("wait", "1500")
            sheets = [s["name"] for s in serve.ctl("css")["sheets"]]
            self.assertIn("plugin:1:omp-bot-remote:styles", sheets, "the phone did not get the bot colours from the host")
            got = {}
            for key, sel in ROLES.items():
                found = serve.ctl("dump", sel)["elements"]
                self.assertTrue(found, "no " + key + " in the composer")
                got[key] = found[-1]["rect"]
            got["cost_text"] = serve.ctl("tree", ROLES["cost"])["nodes"][0]["text"]
            shot = serve.ctl("shot", "composer")
            scale = serve.ctl("dump", "body")["header"]["viewport"]["deviceScaleFactor"]
            box = got["box"]
            got["paint"] = bot_paint(shot["png"], [got["folder"][0], got["send"][1] - 12, width, box[1] + box[3] + 24], scale)
            return got
        finally:
            serve.close()

    def test_send_cost_and_context_fit_the_phone_composer(self):
        root = tempfile.mkdtemp(prefix="omp-phone-composer-")
        model = CostlyModel()
        try:
            packages = phone_packages(os.path.join(root, "made"))
            for width, theme in ((360, "light"), (390, "dark"), (430, "light")):
                with self.subTest(width=width, theme=theme):
                    got = self.composer(os.path.join(root, "%d-%s" % (width, theme)), packages, model, width, theme)
                    why = json.dumps(got)
                    box, paint = got["box"], got["paint"]
                    self.assertGreaterEqual(len(got["cost_text"]), 7, why)
                    self.assertIsNotNone(paint, "the send button is not in the bot's colour " + why)
                    self.assertTrue(inside(paint, box, 4), "the send button spills past the composer " + why)
                    self.assertTrue(inside(got["cost"], box), "the cost is outside the composer " + why)
                    self.assertFalse(overlap(got["cost"], paint), "the send button covers the cost " + why)
                    for key in ("pct", "limit"):
                        self.assertTrue(inside(got[key], box), "the context " + key + " hangs off the composer " + why)
                        self.assertFalse(overlap(got[key], paint), "the send button covers the context " + key + " " + why)
                    self.assertTrue(inside(got["leaf"], got["folder"]), "the folder chip cuts its folder name " + why)
                    self.assertLessEqual(got["folder"][0] + got["folder"][2], got["cost"][0], "the folder chip runs into the cost " + why)
        finally:
            model.shutdown()
            model.server_close()
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
