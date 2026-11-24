import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

HELPERS = Path(__file__).parents[1] / "helpers"
sys.path.insert(0, str(HELPERS))


def load(name):
    spec = importlib.util.spec_from_file_location(f"video_use_{name}", HELPERS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


style = load("style")


def scene(seed, h=228, w=128):
    """A textured frame: smooth blobs, so rescaling it still looks like itself."""
    rng = np.random.default_rng(seed)
    small = rng.integers(0, 255, (h // 8, w // 8), dtype=np.uint8)
    return np.asarray(Image.fromarray(small).resize((w, h), Image.BICUBIC))


def punch(img, s):
    h, w = img.shape
    ch, cw = int(h / s), int(w / s)
    y0, x0 = (h - ch) // 2, (w - cw) // 2
    return np.asarray(Image.fromarray(img[y0:y0 + ch, x0:x0 + cw]).resize((w, h), Image.BILINEAR))


def shot(img, n, rng):
    """n frames of one shot with a little sensor noise."""
    return [np.clip(img.astype(np.int16) + rng.integers(-2, 3, img.shape), 0, 255).astype(np.uint8)
            for _ in range(n)]


class CutDetectionTests(unittest.TestCase):
    def test_cut_types(self):
        rng = np.random.default_rng(0)
        a, b = scene(1), scene(2)
        moved = np.roll(a, 9, axis=1)  # same setup, subject shifted: a jump cut
        frames = (shot(a, 30, rng) + shot(punch(a, 1.25), 30, rng) + shot(a, 30, rng)
                  + shot(b, 30, rng) + shot(moved, 30, rng))
        cuts = style.detect_cuts(np.stack(frames), 30.0)
        self.assertEqual([c["t"] for c in cuts], [1.0, 2.0, 3.0, 4.0])
        self.assertEqual([c["type"] for c in cuts][:3], ["punch_in", "punch_out", "cut"])
        self.assertAlmostEqual(cuts[0]["scale"], 1.25, places=2)

    def test_no_cuts_in_one_noisy_shot(self):
        rng = np.random.default_rng(3)
        self.assertEqual(style.detect_cuts(np.stack(shot(scene(5), 90, rng)), 30.0), [])

    def test_pacing(self):
        cuts = [{"t": 2.0, "type": "punch_in", "scale": 1.2}, {"t": 4.0, "type": "cut", "scale": None}]
        m, shots = style.pacing_metrics(cuts, 6.0)
        self.assertEqual(m["shots"], 3)
        self.assertEqual(m["median_shot_s"], 2.0)
        self.assertEqual(m["cuts_per_min"], 20.0)
        self.assertEqual(m["punch_in_share"], 0.5)


class SpeechTests(unittest.TestCase):
    def test_speech_metrics(self):
        words = [{"type": "word", "text": t, "start": s, "end": s + 0.2}
                 for t, s in [("Stop", 0.3), ("doing", 0.55), ("this.", 0.8), ("um", 1.6), ("Okay", 1.9)]]
        m, _ = style.speech_metrics({"words": words})
        self.assertEqual(m["hook_line"], "Stop doing this.")
        self.assertEqual(m["hook_first_word_s"], 0.3)
        self.assertEqual(m["filler_count"], 1)
        self.assertEqual(m["last_line"], "um Okay")


class ProfileTests(unittest.TestCase):
    def test_relearn_keeps_user_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            st = sdir / "reels" / "references" / "r1"
            st.mkdir(parents=True)
            rec = {"id": "r1", "source": "x.mp4", "meta": {},
                   "analysis": {"format": {"duration_s": 10.0}, "pacing": {"median_shot_s": 2.0},
                                "speech": {"hook_line": "Hi.", "last_line": "Bye."}, "audio": {}}}
            (st / "analysis.json").write_text(json.dumps(rec))
            refs = style.load_refs(sdir / "reels")
            block = style.measured_block(style.aggregate(refs), refs)
            prof = sdir / "reels" / "profile.md"
            prof.write_text(f"# Style\n\n{block}\n\n### Captions\n- yellow highlight word\n")
            # Simulate a refresh with a new measurement
            rec["analysis"]["pacing"]["median_shot_s"] = 3.0
            (st / "analysis.json").write_text(json.dumps(rec))
            refs = style.load_refs(sdir / "reels")
            new = style.measured_block(style.aggregate(refs), refs)
            text = prof.read_text()
            text = text.split(style.MEASURED_START)[0] + new + text.split(style.MEASURED_END, 1)[1]
            self.assertIn("- yellow highlight word", text)
            self.assertIn("Median shot length: 3 s", text)
            self.assertNotIn("Median shot length: 2 s", text)


class RenderStyleTests(unittest.TestCase):
    def test_render_applies_style(self):
        render = load("render")
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "talky"
            d.mkdir()
            (d / "render.json").write_text(json.dumps(
                {"captions": {"chunk_words": 4, "chunk_max_words": 6, "case": "natural",
                              "force_style": "FontName=Arial,FontSize=20"}}))
            render.apply_style(str(d))
            self.assertEqual(render.CHUNK_WORDS, 4)
            self.assertEqual(render.CHUNK_MAX_WORDS, 6)
            self.assertEqual(render.CHUNK_PAUSE_S, 0.3)  # unset keys keep the defaults
            self.assertEqual(render.SUB_FORCE_STYLE, "FontName=Arial,FontSize=20")
            self.assertEqual(render.apply_caption_case("Stop doing this"), "Stop doing this")
            words = [{"type": "word", "text": t, "start": i * 0.3, "end": i * 0.3 + 0.25}
                     for i, t in enumerate("one two three four five six".split())]
            self.assertEqual(len(render.chunk_words(words)), 2)

    def test_style_lookup_by_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "plotcurve").mkdir()
            os.environ["VIDEO_USE_STYLES"] = tmp
            try:
                caps = style.load_render_settings("plotcurve")["captions"]
                self.assertEqual(caps["case"], "upper")
                with self.assertRaises(FileNotFoundError):
                    style.load_render_settings("nope")
            finally:
                del os.environ["VIDEO_USE_STYLES"]


if __name__ == "__main__":
    unittest.main()
