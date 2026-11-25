import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

HELPERS = Path(__file__).parents[1] / "helpers"
sys.path.insert(0, str(HELPERS))


def load(name):
    spec = importlib.util.spec_from_file_location(f"video_use_{name}", HELPERS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


render = load("render")
svg_still = load("svg_still")
BASE_RGB = (0x20, 0x40, 0x60)


def have_chrome():
    try:
        svg_still.find_chrome()
        return True
    except FileNotFoundError:
        return False


def ff(*args):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *map(str, args)], check=True)


def close(px, want, tol=16):
    return all(abs(a - b) <= tol for a, b in zip(px[:3], want))


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name) / "edit dir"
        self.d.mkdir()
        self.base = self.d / "base.mp4"
        ff("-f", "lavfi", "-i", "color=c=0x204060:s=1280x720:d=3:r=25",
           "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-shortest",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", self.base)
        self.out = self.d / "out.mp4"

    def tearDown(self):
        self.tmp.cleanup()

    def frame(self, t):
        p = self.d / f"f_{t}.png"
        ff("-ss", t, "-i", self.out, "-frames:v", 1, p)
        return Image.open(p).convert("RGB")


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not on PATH")
class Composite(_Fixture):
    def test_old_overlay_still_works(self):
        red = self.d / "red.mp4"
        ff("-f", "lavfi", "-i", "color=c=red:s=1280x720:d=1:r=25", "-c:v", "libx264", "-pix_fmt", "yuv420p", red)
        render.build_final_composite(self.base, [{"file": str(red), "start_in_output": 1, "duration": 1}],
                                     None, self.out, self.d)
        self.assertTrue(close(self.frame(1.5).getpixel((640, 360)), (255, 0, 0), 40))
        self.assertTrue(close(self.frame(0.5).getpixel((640, 360)), BASE_RGB))

    def test_png_watermark_top_right(self):
        png = self.d / "logo.png"
        Image.new("RGBA", (100, 50), (0, 255, 0, 255)).save(png)
        render.build_final_composite(self.base, [], None, self.out, self.d,
                                     watermark={"file": str(png), "width": 100, "margin": 20, "opacity": 1})
        f = self.frame(1.0)
        self.assertTrue(close(f.getpixel((1280 - 20 - 50, 20 + 25)), (0, 255, 0)), f.getpixel((1210, 45)))
        self.assertTrue(close(f.getpixel((640, 360)), BASE_RGB))

    @unittest.skipUnless(have_chrome(), "no Chrome")
    def test_svg_overlay_faded(self):
        svg = self.d / "white.svg"
        svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 9">'
                       '<rect width="16" height="9" fill="#ffffff"/></svg>')
        render.build_final_composite(self.base, [{"file": str(svg), "start_in_output": 0.5, "duration": 2,
                                                  "width": 1.0, "fade_in": 0.5}], None, self.out, self.d)
        early = sum(self.frame(0.6).getpixel((640, 360))) / 3
        mid = sum(self.frame(1.5).getpixel((640, 360))) / 3
        self.assertLess(early, mid)
        self.assertGreater(mid, 240)

    def test_webm_without_alpha_fails(self):
        webm = self.d / "opaque.webm"
        ff("-f", "lavfi", "-i", "color=c=red:s=200x200:d=1:r=25", "-c:v", "libvpx-vp9", webm)
        with self.assertRaises(RuntimeError) as cm:
            render.build_final_composite(self.base, [{"file": str(webm), "start_in_output": 0, "duration": 1,
                                                      "anchor": "center"}], None, self.out, self.d)
        self.assertIn("no alpha channel", str(cm.exception))

    def test_webm_with_alpha_keeps_transparency(self):
        webm = self.d / "alpha.webm"
        ff("-f", "lavfi", "-i", "color=c=red@0.0:s=1280x720:d=1:r=25,format=yuva420p,"
           "drawbox=x=0:y=0:w=100:h=100:color=red@1.0:t=fill:replace=1",
           "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-auto-alt-ref", 0, webm)
        render.build_final_composite(self.base, [{"file": str(webm), "start_in_output": 0, "duration": 1}],
                                     None, self.out, self.d)
        f = self.frame(0.5)
        self.assertTrue(close(f.getpixel((50, 50)), (255, 0, 0), 40), f.getpixel((50, 50)))
        self.assertTrue(close(f.getpixel((640, 360)), BASE_RGB), f.getpixel((640, 360)))


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not on PATH")
class ReviewFixes(_Fixture):
    def test_vp8_webm_with_alpha(self):
        webm = self.d / "vp8.webm"
        ff("-f", "lavfi", "-i", "color=c=red@0.0:s=1280x720:d=1:r=25,format=yuva420p,"
           "drawbox=x=0:y=0:w=100:h=100:color=red@1.0:t=fill:replace=1",
           "-c:v", "libvpx", "-pix_fmt", "yuva420p", "-auto-alt-ref", 0, "-b:v", "1M", webm)
        render.build_final_composite(self.base, [{"file": str(webm), "start_in_output": 0, "duration": 1}],
                                     None, self.out, self.d)
        f = self.frame(0.5)
        self.assertTrue(close(f.getpixel((50, 50)), (255, 0, 0), 40), f.getpixel((50, 50)))
        self.assertTrue(close(f.getpixel((640, 360)), BASE_RGB), f.getpixel((640, 360)))

    def test_legacy_opaque_mov_renders(self):
        mov = self.d / "slot.mov"
        ff("-f", "lavfi", "-i", "color=c=red:s=1280x720:d=1:r=25", "-c:v", "prores_ks", "-profile:v", 2, mov)
        render.build_final_composite(self.base, [{"file": str(mov), "start_in_output": 1, "duration": 1}],
                                     None, self.out, self.d)
        self.assertTrue(close(self.frame(1.5).getpixel((640, 360)), (255, 0, 0), 40))

    def test_styled_opaque_webm_still_fails(self):
        webm = self.d / "opaque.webm"
        ff("-f", "lavfi", "-i", "color=c=red:s=200x200:d=1:r=25", "-c:v", "libvpx-vp9", webm)
        with self.assertRaises(RuntimeError):
            render.build_final_composite(self.base, [{"file": str(webm), "start_in_output": 0, "duration": 1,
                                                      "anchor": "top-right", "width": 0.2}],
                                         None, self.out, self.d)

    def test_overlay_after_end_is_skipped(self):
        png = self.d / "late.png"
        Image.new("RGBA", (50, 50), (0, 255, 0, 255)).save(png)
        render.build_final_composite(self.base, [{"file": str(png), "start_in_output": 5, "duration": 1,
                                                  "anchor": "center"}], None, self.out, self.d)
        self.assertTrue(self.out.exists())


if __name__ == "__main__":
    unittest.main()
