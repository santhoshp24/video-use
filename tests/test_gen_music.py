import importlib.util
import json
import subprocess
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


gm = load("gen_music")


class SpaceUrl(unittest.TestCase):
    def test_space_id_maps_to_subdomain(self):
        self.assertEqual(gm.space_url("mrfakename/yue2-3b"), "https://mrfakename-yue2-3b.hf.space")
        self.assertEqual(gm.space_url("Some_User/My.Space"), "https://some-user-my-space.hf.space")

    def test_url_passes_through(self):
        self.assertEqual(gm.space_url("http://127.0.0.1:7860/"), "http://127.0.0.1:7860")

    def test_bad_id(self):
        with self.assertRaises(ValueError):
            gm.space_url("yue2-3b")


class Request(unittest.TestCase):
    def test_instrumental_adds_tags_and_style(self):
        req = gm.build_request("lo-fi, mellow keys.", None, True, "full", 16, 7)
        self.assertEqual(req["lyrics"], gm.INSTRUMENTAL_LYRICS)
        self.assertEqual(req["style"], "lo-fi, mellow keys, instrumental, no vocals")
        self.assertEqual(req["seed"], 7)

    def test_instrumental_not_added_twice(self):
        req = gm.build_request("ambient, Instrumental, No Vocals", None, True, "off", 32, 1)
        self.assertEqual(req["style"], "ambient, Instrumental, No Vocals")

    def test_lyrics_required_without_instrumental(self):
        with self.assertRaises(ValueError):
            gm.build_request("pop", "  ", False, "full", 16, 1)

    def test_cache_key_depends_on_every_field(self):
        a = gm.build_request("pop", "[Verse]\nhi", False, "full", 16, 1)
        keys = {gm.cache_key("x/y", a)}
        for field, value in [("seed", 2), ("planning_mode", "off"), ("render_quality", 32), ("style", "rock")]:
            keys.add(gm.cache_key("x/y", {**a, field: value}))
        keys.add(gm.cache_key("x/z", a))
        self.assertEqual(len(keys), 6)
        self.assertEqual(gm.cache_key("x/y", a), gm.cache_key("x/y", dict(a)))


class Stream(unittest.TestCase):
    def test_complete_event(self):
        text = ('event: generating\ndata: null\n\n'
                'event: complete\ndata: [{"path": "/tmp/a.mp3", "url": "https://s/a.mp3"}, '
                '{"path": "/tmp/a.flac", "url": "https://s/a.flac"}, "X:1", ""]\n\n')
        event, data = gm.parse_sse(text)
        self.assertEqual(event, "complete")
        self.assertEqual(data[1]["url"], "https://s/a.flac")

    def test_error_event(self):
        event, data = gm.parse_sse("event: error\ndata: \"GPU quota exceeded\"\n\n")
        self.assertEqual(event, "error")
        self.assertEqual(data, "GPU quota exceeded")

    def test_file_url_falls_back_to_path(self):
        self.assertEqual(gm.file_url({"path": "/tmp/x.flac"}, "https://b"), "https://b/gradio_api/file=/tmp/x.flac")
        self.assertIsNone(gm.file_url(None, "https://b"))


class Generate(unittest.TestCase):
    def test_downloads_flac_and_writes_sidecar(self):
        data = [{"url": "https://s/a.mp3"}, {"url": "https://s/a.flac"}, "X:1\nK:C", ""]
        req = gm.build_request("pop", None, True, "full", 16, 1)
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(gm, "call_space", return_value=data), \
                mock.patch.object(gm, "download") as dl:
            dest = gm.generate("x/y", req, Path(d) / "music_abc.flac", "flac", None, 10)
            dl.assert_called_once_with("https://s/a.flac", dest, None)
            meta = json.loads(dest.with_suffix(".json").read_text())
            self.assertEqual(meta["abc_score"], "X:1\nK:C")
            self.assertIn("CC BY-NC", meta["license"])

    def test_falls_back_to_mp3_and_keeps_its_extension(self):
        data = [{"url": "https://s/a.mp3"}, None, "", ""]
        req = gm.build_request("pop", None, True, "full", 16, 1)
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(gm, "call_space", return_value=data), \
                mock.patch.object(gm, "download"):
            dest = gm.generate("x/y", req, Path(d) / "music_abc.flac", "flac", None, 10)
            self.assertEqual(dest.suffix, ".mp3")


class Cli(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(HELPERS / "gen_music.py"), *args],
                              capture_output=True, text=True)

    def test_without_generate_sends_nothing_and_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.run_cli("--style", "synthwave", "--style", "acoustic", "--instrumental",
                             "--seed", "1", "--seed", "2", "--out-dir", d)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertEqual(r.stdout.count("not generated"), 5)  # 4 beds + the summary line
            self.assertIn("--generate", r.stdout)

    def test_dry_run_exits_0_and_reports_cache(self):
        with tempfile.TemporaryDirectory() as d:
            req = gm.build_request("synthwave", None, True, "full", 16, 42)
            (Path(d) / f"music_{gm.cache_key(gm.DEFAULT_SPACE, req)}.flac").write_bytes(b"x")
            r = self.run_cli("--style", "synthwave", "--instrumental", "--out-dir", d, "--dry-run")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("cached", r.stdout)

    def test_missing_lyrics_is_an_error(self):
        r = self.run_cli("--style", "pop", "--dry-run")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("lyrics", r.stderr)


if __name__ == "__main__":
    unittest.main()
