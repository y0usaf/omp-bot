import gzip
import math
import os
import re
import unittest
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WHALE = os.path.join(ROOT, "tern", "marks", "whale")
NS = "{http://www.w3.org/2000/svg}"
HREF = ("href", "{http://www.w3.org/1999/xlink}href")
TONE = "#00f"


def parse_rings(d):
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


def inside(p, ring):
    px, py = p
    hit = False
    for i in range(len(ring)):
        (x0, y0), (x1, y1) = ring[i - 1], ring[i]
        if (y0 > py) != (y1 > py) and px < x0 + (py - y0) * (x1 - x0) / (y1 - y0):
            hit = not hit
    return hit


def centroid(p):
    a, cx, cy = 0.0, 0.0, 0.0
    for i in range(len(p)):
        x0, y0 = p[i - 1]
        x1, y1 = p[i]
        c = x0 * y1 - x1 * y0
        a, cx, cy = a + c, cx + (x0 + x1) * c, cy + (y0 + y1) * c
    return cx / (3 * a), cy / (3 * a)


def iter_cells(path):
    root = ET.fromstring(gzip.open(path).read())
    defs = {e.get("id"): e for d in root.findall(NS + "defs") for e in d}
    for cell in root:
        if cell.tag != NS + "g":
            continue
        ref = next((e.get(h) for e in cell.iter() for h in HREF if e.get(h)), None)
        src = defs[ref[1:]] if ref else cell
        yield list(src.iter(NS + "path"))


class WhaleEyesTest(unittest.TestCase):
    def test_whale_eyes_never_overlap_and_keep_clean_working_gap(self):
        checked = 0
        for fn in sorted(os.listdir(WHALE)):
            if not fn.endswith(".svgz") or re.search(r"\.\d+\.svgz$", fn):
                continue
            path = os.path.join(WHALE, fn)
            for idx, paths in enumerate(iter_cells(path)):
                plain = next((p for p in paths if not p.get("fill") and not p.get("fill-opacity")), None)
                if plain is None:
                    continue
                rings = parse_rings(plain.get("d"))
                if len(rings) < 3:
                    continue
                body = max(rings, key=area)
                eyes = [r for r in rings if r is not body and inside(centroid(r), body) and area(r) >= 5000]
                if len(eyes) != 2:
                    continue
                checked += 1
                ov = sum(inside(p, eyes[1]) for p in eyes[0]) + sum(inside(p, eyes[0]) for p in eyes[1])
                self.assertEqual(ov, 0, "%s[%d] eyes overlap (%d vertices)" % (fn, idx, ov))
                if fn.startswith("working"):
                    gap = min(math.hypot(a[0] - b[0], a[1] - b[1]) for a in eyes[0] for b in eyes[1])
                    self.assertGreaterEqual(gap, 80.0, "%s[%d] working eye gap too small: %.1f" % (fn, idx, gap))
        self.assertGreater(checked, 4000)

    def test_whale_phone_working_eyes_stay_separate(self):
        path = os.path.join(WHALE, "phone", "workinga.svgz")
        checked = 0
        for idx, paths in enumerate(iter_cells(path)):
            plain = next((p for p in paths if not p.get("fill") and not p.get("fill-opacity")), None)
            if plain is None:
                continue
            rings = parse_rings(plain.get("d"))
            if len(rings) < 3:
                continue
            body = max(rings, key=area)
            eyes = [r for r in rings if r is not body and inside(centroid(r), body) and area(r) >= 300]
            if len(eyes) != 2:
                continue
            checked += 1
            ov = sum(inside(p, eyes[1]) for p in eyes[0]) + sum(inside(p, eyes[0]) for p in eyes[1])
            self.assertEqual(ov, 0, "phone/workinga[%d] eyes overlap" % idx)
            gap = min(math.hypot(a[0] - b[0], a[1] - b[1]) for a in eyes[0] for b in eyes[1])
            self.assertGreaterEqual(gap, 35.0, "phone/workinga[%d] eye gap too small: %.1f" % (idx, gap))
        self.assertGreater(checked, 400)


if __name__ == "__main__":
    unittest.main()
