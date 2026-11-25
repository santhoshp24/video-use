import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HELPERS = Path(__file__).parents[1] / "helpers"
sys.path.insert(0, str(HELPERS))


def load(name):
    spec = importlib.util.spec_from_file_location(f"video_use_{name}", HELPERS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ov = load("overlays")


def fake_rasterize(svg, out, width=None, height=None, chrome=None):
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"png")
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.brand = self.d / "brand lib"
        self.brand.mkdir()
        self.env = mock.patch.dict(os.environ, {"VIDEO_USE_BRAND": str(self.brand)})
        self.env.start()
        self.rast = mock.patch.object(ov.svg_still, "rasterize", side_effect=fake_rasterize)
        self.rast_mock = self.rast.start()

    def tearDown(self):
        self.rast.stop()
        self.env.stop()
        self.tmp.cleanup()

    def svg(self, name="g.svg", vb="0 0 400 100"):
        p = self.d / name
        p.write_text(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vb}"><rect width="9" height="9"/></svg>')
        return p

    def plan(self, overlays, w=1920, h=1080, dur=20.0, **kw):
        return ov.plan_overlays(overlays, w, h, dur, self.d, **kw)

    def overlay_filter(self, plan, i):
        return next(f for f in plan.filters if f"[a{i}]overlay=" in f)

    def chain(self, plan, i):
        return next(f for f in plan.filters if f.startswith(f"[{i}:v]"))


class OldEntries(Base):
    def test_old_entry_unchanged(self):
        p = self.plan([{"file": "a.mp4", "start_in_output": 2, "duration": 3}])
        self.assertEqual(p.filters, [f"[1:v]setpts=PTS-STARTPTS+{float(2)}/TB[a1]",
                                     "[0:v][a1]overlay=enable='between(t,2.000,5.000)'[v1]"])
        self.assertEqual(p.inputs, ["-i", str((self.d / "a.mp4").resolve())])
        self.assertEqual(p.out_label, "[v1]")

    def test_no_overlays(self):
        p = self.plan([])
        self.assertEqual((p.inputs, p.filters, p.out_label), ([], [], "[0:v]"))


class Placement(Base):
    def test_anchor_math(self):
        e = {"file": "a.png", "start_in_output": 0, "duration": 1, "margin": 0.04}
        f = self.overlay_filter(self.plan([{**e, "anchor": "top-right"}]), 1)
        self.assertIn("x=main_w-overlay_w-43:y=43", f)
        f = self.overlay_filter(self.plan([{**e, "anchor": "top-right"}], w=1080, h=1920), 1)
        self.assertIn("x=main_w-overlay_w-43:y=43", f)
        f = self.overlay_filter(self.plan([{**e, "anchor": "bottom-left"}]), 1)
        self.assertIn("x=43:y=main_h-overlay_h-43", f)
        f = self.overlay_filter(self.plan([{**e, "anchor": "center"}]), 1)
        self.assertIn("x=(main_w-overlay_w)/2:y=(main_h-overlay_h)/2", f)

    def test_xy_override(self):
        p = self.plan([{"file": "a.png", "start_in_output": 0, "duration": 1,
                        "x": 100, "y": 200, "anchor": "bottom-right"}])
        self.assertIn("x=100:y=200", self.overlay_filter(p, 1))

    def test_width_fraction_and_pixels(self):
        p = self.plan([{"file": "a.png", "start_in_output": 0, "duration": 1, "width": 0.25}])
        self.assertIn("scale=480:-1", self.chain(p, 1))
        p = self.plan([{"file": "a.png", "start_in_output": 0, "duration": 1, "width": 300}])
        self.assertIn("scale=300:-1", self.chain(p, 1))

    def test_svg_rasterized_at_onscreen_size(self):
        svg = self.svg("lower third.svg")
        p = self.plan([{"file": str(svg), "start_in_output": 0, "duration": 1, "width": 0.25}])
        kw = self.rast_mock.call_args
        self.assertEqual((kw.kwargs.get("width"), kw.kwargs.get("height")), (480, 120))
        cache = Path(p.inputs[-1])
        self.assertEqual(cache.parent, (self.d / "graphics" / "cache").resolve())
        self.assertRegex(cache.name, r"^lower third_[0-9a-f]{10}_480x120\.png$")
        self.assertNotIn("scale=", self.chain(p, 1))

    def test_image_input_flags(self):
        p = self.plan([{"file": "a.png", "start_in_output": 1, "duration": 5}])
        self.assertEqual(p.inputs, ["-loop", "1", "-t", "5.000", "-i", str((self.d / "a.png").resolve())])
        p = self.plan([{"file": "a.webm", "start_in_output": 1, "duration": 5}])
        self.assertEqual(p.inputs, ["-c:v", "libvpx-vp9", "-i", str((self.d / "a.webm").resolve())])

    def test_opacity_and_fades(self):
        p = self.plan([{"file": "a.png", "start_in_output": 4, "duration": 5,
                        "opacity": 0.7, "fade_in": 0.25, "fade_out": 0.5}])
        c = self.chain(p, 1)
        parts = ["format=rgba", "colorchannelmixer=aa=0.7", "fade=t=in:st=4.000:d=0.250:alpha=1",
                 "fade=t=out:st=8.500:d=0.500:alpha=1"]
        idx = [c.index(s) for s in parts]
        self.assertEqual(idx, sorted(idx), c)


class Watermark(Base):
    def test_watermark_first_and_full_length(self):
        logo = self.svg("logo.svg")
        p = self.plan([{"file": "a.png", "start_in_output": 1, "duration": 2}], dur=12,
                      watermark={"file": str(logo)})
        self.assertTrue(p.inputs[-1].endswith("a.png"))  # watermark is input 1, a.png input 2
        wm = self.overlay_filter(p, 1)
        self.assertIn("between(t,0.000,12.000)", wm)
        wm_out = re.search(r"(\[v1\])$", wm).group(1)
        self.assertTrue(self.overlay_filter(p, 2).startswith(wm_out))

    def test_window_clamped_to_end(self):
        logo = self.svg("logo.svg")
        p = self.plan([{"file": "a.png", "start_in_output": 10, "duration": 5, "fade_out": 0.5}], dur=12,
                      watermark={"file": str(logo), "to": 30})
        self.assertIn("between(t,0.000,12.000)", self.overlay_filter(p, 1))
        self.assertIn("between(t,10.000,12.000)", self.overlay_filter(p, 2))
        self.assertIn("fade=t=out:st=11.500:d=0.500:alpha=1", self.chain(p, 2))

    def test_brand_resolution_and_defaults(self):
        (self.brand / "logo.png").write_bytes(b"x")
        self.assertEqual(ov.resolve_file("brand:logo", self.d), self.brand / "logo.png")
        with self.assertRaises(FileNotFoundError):
            ov.resolve_file("brand:missing", self.d)
        wm = ov.expand_watermark(True, 10)
        self.assertEqual((wm["file"], wm["anchor"], wm["width"], wm["opacity"]), ("brand:logo", "top-right", 0.10, 0.8))
        (self.brand / "brand.json").write_text(json.dumps({"watermark": {"opacity": 0.5, "anchor": "top-left"}}))
        wm = ov.expand_watermark({"anchor": "bottom-right"}, 10)
        self.assertEqual((wm["opacity"], wm["anchor"], wm["duration"]), (0.5, "bottom-right", 10))


class CaptionZone(Base):
    def test_caption_zone_warning(self):
        e = {"file": "a.png", "start_in_output": 0, "duration": 1}
        p = self.plan([{**e, "anchor": "bottom-left"}], subtitles=True)
        self.assertEqual(len(p.warnings), 1)
        self.assertIn("a.png", p.warnings[0])
        self.assertEqual(self.plan([{**e, "anchor": "top-right"}], subtitles=True).warnings, [])
        self.assertEqual(self.plan([{**e, "anchor": "bottom-left"}], subtitles=False).warnings, [])


class Windows(Base):
    def test_window_after_end_skipped_with_warning(self):
        p = self.plan([{"file": "late.png", "start_in_output": 15, "duration": 2},
                       {"file": "ok.png", "start_in_output": 1, "duration": 2}], dur=12)
        self.assertEqual(p.inputs.count("-i"), 1)
        self.assertTrue(p.inputs[-1].endswith("ok.png"))
        self.assertTrue(any("late.png" in w for w in p.warnings), p.warnings)
        self.assertIn("[1:v]", p.filters[0])

    def test_watermark_to_before_from_rejected(self):
        with self.assertRaises(ValueError):
            ov.expand_watermark({"from": 5, "to": 3}, 10)


class BrandInit(Base):
    def test_init_brand_creates_library(self):
        logo, white, font = self.svg("logo.svg"), self.svg("logo-white.svg"), self.d / "Brand.ttf"
        font.write_bytes(b"not really a font")
        bd = ov.init_brand([logo, white], ["#112233"], [font])
        self.assertEqual(bd, self.brand)
        for name in ("logo.svg", "logo-white.svg", "fonts/Brand.ttf"):
            self.assertTrue((self.brand / name).exists(), name)
        data = json.loads((self.brand / "brand.json").read_text())
        self.assertEqual(data["watermark"]["file"], "brand:logo")
        self.assertEqual(data["palette"], ["#112233"])
        self.assertEqual(data["fonts"], ["Brand.ttf"])
        self.assertEqual(data["font_families"], ["Brand"])  # unreadable font falls back to its file name

    def test_init_brand_keeps_existing_json(self):
        (self.brand / "brand.json").write_text(json.dumps({"watermark": {"opacity": 0.5}}))
        ov.init_brand([self.svg("logo.svg")], None, None)
        data = json.loads((self.brand / "brand.json").read_text())
        self.assertEqual(data["watermark"]["opacity"], 0.5)
        self.assertEqual(data["watermark"]["file"], "brand:logo")


if __name__ == "__main__":
    unittest.main()
