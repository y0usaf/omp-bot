import base64
import json
import os
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPL_MODE = ROOT / "omp" / "repl-mode.ts"


def make_png(w: int, h: int, noise: bool = True) -> bytes:
    rng = 0x12345678
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            if noise:
                rng = (rng * 1103515245 + 12345) & 0x7FFFFFFF
                raw.extend(((rng >> 16) & 0xFF, (rng >> 8) & 0xFF, rng & 0xFF))
            else:
                raw.extend((220, 40, 40) if x < w // 2 else (40, 40, 220))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 1)) + chunk(b"IEND", b"")


@unittest.skipUnless(shutil.which("bun") and shutil.which("luin-shell"), "bun and luin-shell required")
class LuinImageTest(unittest.TestCase):
    def test_large_png_image_attachment_and_doc(self):
        with tempfile.TemporaryDirectory(prefix="luin-img-test-") as td:
            td_path = Path(td)
            big_png = make_png(600, 360, noise=True)
            self.assertGreater(len(big_png), 500_000)
            png_path = td_path / "big.png"
            png_path.write_bytes(big_png)
            txt_path = td_path / "not_img.txt"
            txt_path.write_text("hello")
            harness = td_path / "run.ts"
            harness.write_text(
                f"""
Bun.plugin({{
  name: "mock-pi",
  setup(build) {{
    build.onResolve({{ filter: /^@oh-my-pi\\/pi-coding-agent$/ }}, () => ({{ path: "mock-pi", namespace: "mock" }}));
    build.onLoad({{ filter: /.*/, namespace: "mock" }}, () => ({{ contents: "export const ExtensionRunner = undefined;", loader: "js" }}));
  }},
}});
const {{ default: ext }} = await import({json.dumps(str(REPL_MODE))});
let tool: any = null;
const pi: any = {{
  on() {{}},
  getActiveTools: () => [],
  setActiveTools: async () => {{}},
  getAllTools: () => [],
  typebox: {{ Type: {{ Object: (x: any) => x, String: (x: any) => x, Number: (x: any) => x, Boolean: (x: any) => x, Optional: (x: any) => x }} }},
  registerTool(t: any) {{ tool = t; }},
}};
await ext(pi);
const t0 = performance.now();
const r1 = await tool.execute("c1", {{ command: "image {png_path}" }});
const dt1 = performance.now() - t0;
const r2 = await tool.execute("c2", {{ command: "image {txt_path}" }});
const r3 = await tool.execute("c3", {{ command: "image {td_path / 'missing.png'}" }});
await tool.execute("c4", {{ command: "", reset: true }});
console.log(JSON.stringify({{
  description: tool.description,
  dt1,
  r1_ok: !r1.isError,
  r1_text: r1.content[0]?.text ?? "",
  r1_img_count: r1.content.filter((c: any) => c.type === "image").length,
  r1_img_mime: r1.content.find((c: any) => c.type === "image")?.mimeType,
  r1_img_len: r1.content.find((c: any) => c.type === "image")?.data?.length ?? 0,
  r1_img_b64: r1.content.find((c: any) => c.type === "image")?.data ?? "",
  r2_err: r2.isError === true,
  r3_err: r3.isError === true,
}}));
process.exit(0);
"""
            )
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": td,
                "XDG_RUNTIME_DIR": td,
                "OMP_REPL_MODE_LANG": "luin-shell",
                "OMP_REPL_MODE_TOOL": "bash",
                "OMP_REPL_MODE_NO_BRIDGE": "1",
            }
            t0 = time.monotonic()
            proc = subprocess.run(["bun", str(harness)], env=env, capture_output=True, text=True, timeout=15)
            elapsed = time.monotonic() - t0
            self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}")
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertIn("image <path>", data["description"])
            self.assertTrue(data["r1_ok"], data["r1_text"])
            self.assertEqual(data["r1_img_count"], 1)
            self.assertEqual(data["r1_img_mime"], "image/png")
            self.assertNotIn("__OMP_LUIN_IMAGE_", data["r1_text"])
            self.assertEqual(base64.b64decode(data["r1_img_b64"]), big_png)
            self.assertLess(data["dt1"], 1000.0, f"too slow: {data['dt1']}ms")
            self.assertLess(elapsed, 5.0)
            self.assertTrue(data["r2_err"])
            self.assertTrue(data["r3_err"])


if __name__ == "__main__":
    unittest.main()
