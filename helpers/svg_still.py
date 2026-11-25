"""Turn an SVG into a transparent PNG at an exact pixel size, with headless Chrome.

Chrome is the same engine HyperFrames renders with, so a graphic drawn still
here and animated in a HyperFrames slot looks the same: fonts, filters and
anti-aliasing match. Rasterize at the size the graphic occupies on screen;
never render small and scale up.

Brand fonts in <brand>/fonts/ (default ~/video-use-brand/fonts) are loaded
with @font-face, so text uses the real font even when it isn't installed.

Usage:
    python helpers/svg_still.py logo.svg -o logo.png --width 240
    python helpers/svg_still.py card.svg -o card.png --width 1920 --height 1080
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

FONT_EXTS = {".ttf", ".otf", ".woff", ".woff2"}


def brand_dir() -> Path:
    env = os.environ.get("VIDEO_USE_BRAND")
    return Path(env).expanduser() if env else Path.home() / "video-use-brand"


def _svg_root_tag(text: str) -> str:
    m = re.search(r"<svg\b[^>]*>", text, re.S)
    return m.group(0) if m else ""


def _attr(tag: str, name: str) -> str | None:
    m = re.search(rf'\b{name}\s*=\s*["\']([^"\']*)["\']', tag)
    return m.group(1) if m else None


def svg_intrinsic_size(svg: Path) -> tuple[float, float]:
    tag = _svg_root_tag(svg.read_text(encoding="utf-8"))
    vb = _attr(tag, "viewBox")
    if vb:
        parts = re.split(r"[\s,]+", vb.strip())
        if len(parts) == 4:
            w, h = float(parts[2]), float(parts[3])
            if w > 0 and h > 0:
                return w, h
    w, h = _attr(tag, "width"), _attr(tag, "height")
    num = re.compile(r"^\s*([0-9.]+)\s*(px)?\s*$")
    if w and h and num.match(w) and num.match(h):
        return float(num.match(w).group(1)), float(num.match(h).group(1))
    raise ValueError(f"{svg}: no viewBox or numeric width/height, so its aspect ratio is unknown")


def target_size(svg: Path, width: int | None, height: int | None) -> tuple[int, int]:
    iw, ih = svg_intrinsic_size(svg)
    if width and height:
        s = min(width / iw, height / ih)
        return max(1, round(iw * s)), max(1, round(ih * s))
    if width:
        return int(width), max(1, round(width * ih / iw))
    if height:
        return max(1, round(height * iw / ih)), int(height)
    return max(1, round(iw)), max(1, round(ih))


def _chrome_candidates() -> list[Path]:
    c: list[Path] = []
    for base in filter(None, [os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
                              os.environ.get("LOCALAPPDATA")]):
        c += [Path(base) / "Google/Chrome/Application/chrome.exe",
              Path(base) / "Microsoft/Edge/Application/msedge.exe"]
    c += [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
          Path("/usr/bin/google-chrome"), Path("/usr/bin/chromium"), Path("/usr/bin/chromium-browser")]
    for root in filter(None, [os.environ.get("LOCALAPPDATA") and Path(os.environ["LOCALAPPDATA"]) / "ms-playwright",
                              Path.home() / ".cache/ms-playwright"]):
        if root.exists():
            c += sorted(root.glob("chromium-*/chrome-win*/chrome.exe"), reverse=True)
            c += sorted(root.glob("chromium-*/chrome-linux*/chrome"), reverse=True)
    return c


def find_chrome(explicit: str | None = None) -> Path:
    if explicit:
        p = Path(explicit)
        if p.exists():
            return p
        raise FileNotFoundError(f"Chrome not found at {explicit}")
    env = os.environ.get("VIDEO_USE_CHROME")
    cands = ([Path(env)] if env else []) + _chrome_candidates()
    for p in cands:
        if p.exists():
            return p
    raise FileNotFoundError("no Chrome/Chromium found; set VIDEO_USE_CHROME. Looked in: "
                            + ", ".join(str(p) for p in cands))


def _font_info(path: Path) -> tuple[str, int, str]:
    """(family, weight, style). Typographic family (name ID 16) first, so a font's
    Regular and Bold files share one family and differ by weight, as CSS expects."""
    try:
        from fontTools.ttLib import TTFont

        with TTFont(str(path), lazy=True) as font:
            names = font["name"]
            family = names.getDebugName(16) or names.getDebugName(1)
            os2 = font["OS/2"] if "OS/2" in font else None
            weight = int(os2.usWeightClass) if os2 else 400
            italic = bool(os2.fsSelection & 1) if os2 else False
        if family:
            return family, weight, "italic" if italic else "normal"
    except Exception:  # noqa: BLE001 - any unreadable font falls back to its file name
        pass
    return path.stem, 400, "normal"


def _font_files(font_dir: Path) -> list[Path]:
    if not font_dir.is_dir():
        return []
    return [f for f in sorted(font_dir.iterdir()) if f.suffix.lower() in FONT_EXTS]


def font_families(font_dir: Path) -> list[str]:
    """Family names to use in SVG font-family, one per family."""
    return sorted({_font_info(f)[0] for f in _font_files(font_dir)})


def font_faces(font_dir: Path) -> str:
    rules = []
    for f in _font_files(font_dir):
        fam, weight, style = _font_info(f)
        rules.append(f'@font-face{{font-family:"{fam.replace(chr(34), "")}";font-weight:{weight};'
                     f'font-style:{style};src:url("{f.resolve().as_uri()}")}}')
    return "\n".join(rules)


def rasterize(svg: Path, out: Path, width: int | None = None, height: int | None = None,
              chrome: str | None = None) -> Path:
    svg, out = Path(svg).resolve(), Path(out).resolve()
    w, h = target_size(svg, width, height)
    text = svg.read_text(encoding="utf-8")
    text = re.sub(r"<\?xml[^>]*\?>|<!DOCTYPE[^>]*>", "", text, flags=re.I).strip()
    page = (f'<!doctype html><html><head><meta charset="utf-8"><base href="{svg.parent.as_uri()}/">'
            f"<style>{font_faces(brand_dir() / 'fonts')}\n"
            f"html,body{{margin:0;padding:0;background:transparent;overflow:hidden}}"
            f"svg{{display:block;width:{w}px;height:{h}px}}</style></head><body>{text}</body></html>")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    exe = find_chrome(chrome)
    with tempfile.TemporaryDirectory() as tmp:
        html = Path(tmp) / "page.html"
        html.write_text(page, encoding="utf-8")
        # headless=new keeps the transparent default background on current Chrome.
        cmd = [str(exe), "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
               f"--user-data-dir={Path(tmp) / 'profile'}", "--force-device-scale-factor=1",
               "--default-background-color=00000000", f"--window-size={w},{h}",
               f"--screenshot={out}", html.as_uri()]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if not out.exists():
        raise RuntimeError(f"Chrome did not write {out.name}: {proc.stderr[-500:]}")
    im = Image.open(out).convert("RGBA")
    if im.size != (w, h):
        im = im.crop((0, 0, w, h))
    if im.getchannel("A").getextrema()[1] == 0:
        raise RuntimeError(f"{svg.name}: rendered fully transparent (empty SVG, or an unresolved reference)")
    im.save(out)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="SVG to transparent PNG with headless Chrome")
    ap.add_argument("svg", type=Path)
    ap.add_argument("-o", "--output", type=Path, required=True)
    ap.add_argument("--width", type=int, default=None)
    ap.add_argument("--height", type=int, default=None)
    ap.add_argument("--chrome", default=None, help="Path to Chrome/Chromium (else VIDEO_USE_CHROME, then autodetect)")
    args = ap.parse_args()
    try:
        out = rasterize(args.svg, args.output, args.width, args.height, args.chrome)
    except (ValueError, FileNotFoundError, RuntimeError) as e:
        sys.exit(str(e))
    print(f"{out} ({Image.open(out).size[0]}x{Image.open(out).size[1]})")


if __name__ == "__main__":
    main()
