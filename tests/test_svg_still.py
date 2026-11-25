import importlib.util
import shutil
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


ss = load("svg_still")


def have_chrome():
    try:
        ss.find_chrome()
        return True
    except FileNotFoundError:
        return False


def write_svg(folder: Path, body: str, attrs: str, name="g.svg") -> Path:
    p = folder / name
    p.write_text(f'<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg" {attrs}>{body}</svg>',
                 encoding="utf-8")
    return p


class Sizes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_size_from_viewbox(self):
        svg = write_svg(self.d, "", 'viewBox="0 0 400 100"')
        self.assertEqual(ss.svg_intrinsic_size(svg), (400.0, 100.0))
        self.assertEqual(ss.target_size(svg, 240, None), (240, 60))

    def test_size_from_width_height_attrs(self):
        svg = write_svg(self.d, "", 'width="300px" height="150"')
        self.assertEqual(ss.svg_intrinsic_size(svg), (300.0, 150.0))

    def test_fit_inside_box(self):
        svg = write_svg(self.d, "", 'viewBox="0 0 400 100"')
        self.assertEqual(ss.target_size(svg, 200, 200), (200, 50))

    def test_no_size_raises(self):
        svg = write_svg(self.d, "", 'width="100%"', name="nosize.svg")
        with self.assertRaises(ValueError) as cm:
            ss.svg_intrinsic_size(svg)
        self.assertIn("nosize.svg", str(cm.exception))


class Fonts(unittest.TestCase):
    def test_font_faces_uri_with_spaces(self):
        fonts = sorted(Path("C:/Windows/Fonts").glob("*.ttf")) if Path("C:/Windows/Fonts").exists() else []
        if not fonts:
            self.skipTest("no system .ttf to copy")
        with tempfile.TemporaryDirectory() as t:
            fd = Path(t) / "My Brand" / "fonts"
            fd.mkdir(parents=True)
            shutil.copy(fonts[0], fd / "Brand Font.ttf")
            css = ss.font_faces(fd)
            self.assertIn("@font-face", css)
            self.assertIn("%20", css)

    def test_font_faces_keep_weight_and_style(self):
        win = Path("C:/Windows/Fonts")
        files = [win / n for n in ("arial.ttf", "arialbd.ttf", "ariali.ttf")]
        if not all(f.exists() for f in files):
            self.skipTest("Arial regular/bold/italic not installed")
        with tempfile.TemporaryDirectory() as t:
            for f in files:
                shutil.copy(f, Path(t) / f.name)
            rules = ss.font_faces(Path(t)).splitlines()
            by_file = {r.split("/")[-1].split('"')[0]: r for r in rules}
            self.assertIn("font-weight:400", by_file["arial.ttf"])
            self.assertIn("font-weight:700", by_file["arialbd.ttf"])
            self.assertIn("font-style:italic", by_file["ariali.ttf"])
            self.assertIn("font-style:normal", by_file["arialbd.ttf"])
            self.assertTrue(all('font-family:"Arial"' in r for r in rules), rules)
            self.assertEqual(ss.font_families(Path(t)), ["Arial"])

    def test_font_faces_missing_dir(self):
        self.assertEqual(ss.font_faces(Path("C:/definitely/not/here")), "")


class Chrome(unittest.TestCase):
    def test_find_chrome_explicit_missing(self):
        with self.assertRaises(FileNotFoundError):
            ss.find_chrome("C:/nope/chrome.exe")


@unittest.skipUnless(have_chrome(), "no Chrome/Chromium found")
class Rasterize(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name) / "with space"
        self.d.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_rasterize_real(self):
        svg = write_svg(self.d, '<rect x="50" y="25" width="100" height="50" fill="#ff0000"/>',
                        'viewBox="0 0 200 100"')
        out = ss.rasterize(svg, self.d / "out.png", width=400)
        im = Image.open(out)
        self.assertEqual(im.size, (400, 200))
        self.assertEqual(im.mode, "RGBA")
        self.assertEqual(im.getpixel((0, 0))[3], 0)
        r, g, b, a = im.getpixel((200, 100))
        for got, want in zip((r, g, b, a), (255, 0, 0, 255)):
            self.assertLessEqual(abs(got - want), 8, im.getpixel((200, 100)))

    def test_rasterize_empty_svg_fails(self):
        svg = write_svg(self.d, "", 'viewBox="0 0 100 100"')
        with self.assertRaises(RuntimeError) as cm:
            ss.rasterize(svg, self.d / "empty.png", width=100)
        self.assertIn("fully transparent", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
