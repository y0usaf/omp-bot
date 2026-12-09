import gzip
import json
import math
import os
import re
import unittest
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MARKS = os.path.join(ROOT, "tern", "marks")
NS = "{http://www.w3.org/2000/svg}"
HREF = ("href", "{http://www.w3.org/1999/xlink}href")
TONE = "#00f"
STEP_PX = 3.0
TONE_STEP = 0.25


def rings(d):
    out = []
    for ring in re.findall(r"M[^M]*", d):
        n = [int(v) for v in re.findall(r"-?\d+", ring)]
        x, y, pts = n[0], n[1], [(n[0], n[1])]
        for k in range(2, len(n) - 1, 2):
            x, y = x + n[k], y + n[k + 1]
            pts.append((x, y))
        out.append(pts)
    return out


def area(p):
    return abs(sum(p[i][0] * p[i - 1][1] - p[i - 1][0] * p[i][1] for i in range(len(p)))) / 2


def gap(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy or 1)))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def apart(a, b):
    one = lambda p, q: max(min(gap(x, q[i - 1], q[i]) for i in range(len(q))) for x in p)
    return max(one(a, b), one(b, a))


def frames(path):
    root = ET.fromstring(gzip.open(path).read())
    defs = {e.get("id"): e for d in root.iter(NS + "defs") for e in d}
    out = []
    for cell in root:
        if cell.tag == NS + "defs":
            continue
        scale = float(re.search(r"scale\((\S+)\)", cell.get("transform")).group(1))
        ref = next((e.get(h) for e in cell.iter() for h in HREF if e.get(h)), None)
        paths = list((defs[ref[1:]] if ref else cell).iter(NS + "path"))
        plain = [rings(p.get("d")) for p in paths if p.get("fill") != TONE]
        body = max(plain[-1], key=area)
        tone = sum(area(r[0]) - sum(area(h) for h in r[1:]) for r in (rings(p.get("d")) for p in paths if p.get("fill") == TONE))
        out.append((body, tone, scale))
    return out


class MarkMorphTest(unittest.TestCase):
    def test_a_toned_shape_morphs_into_a_glyph_without_a_pop(self):
        morphs = 0
        for name in sorted(os.listdir(MARKS)):
            if not name.endswith(".json"):
                continue
            with open(os.path.join(MARKS, name)) as f:
                if not json.load(f).get("tone"):
                    continue
            shape = name[: -len(".json")]
            rest = frames(os.path.join(MARKS, shape, "rest.svgz"))[0][1]
            sheets = sorted(n for n in os.listdir(os.path.join(MARKS, shape)) if n.endswith(".svgz") and not re.search(r"\.\d+\.svgz$", n))
            for sheet in sheets:
                got = frames(os.path.join(MARKS, shape, sheet))
                toned = [i for i, f in enumerate(got) if f[1] > 0]
                if not toned or len(toned) == len(got):
                    continue
                morphs += 1
                for i in range(min(len(got) - 1, toned[-1] + 1)):
                    (a, ta, k), (b, tb, _) = got[i], got[i + 1]
                    with self.subTest(shape=shape, sheet=sheet, frame=i):
                        self.assertLessEqual(apart(a, b) * k, STEP_PX, "the outline jumps between frames %d and %d" % (i, i + 1))
                        self.assertLessEqual(abs(ta - tb) / rest, TONE_STEP, "the second tone pops between frames %d and %d" % (i, i + 1))
        self.assertGreater(morphs, 0)


if __name__ == "__main__":
    unittest.main()
