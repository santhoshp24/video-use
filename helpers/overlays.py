"""Overlay entries from edl.json -> ffmpeg inputs and filter chains.

Pure planning: no ffmpeg runs here (SVGs are rasterized through svg_still).
render.py's build_final_composite feeds the result into its one composite pass,
then adds subtitles LAST (Hard Rule 1). Every overlay keeps the setpts shift
so its frame 0 lands at its window start (Hard Rule 4).

Overlay entry keys (all optional except file/start_in_output/duration):
    anchor   top-left | top | top-right | left | center | right |
             bottom-left | bottom | bottom-right        (default top-left)
    margin   <=1: fraction of the frame's shorter side; >1: pixels (default 0)
    x, y     explicit top-left position in pixels; overrides anchor/margin
    width    <=1: fraction of frame width; >1: pixels
    height   <=1: fraction of frame height; >1: pixels
    opacity  0-1 (default 1)
    fade_in, fade_out   seconds, alpha only (default 0)
    opaque   true: skip the alpha check for a deliberately opaque .webm/.mov

file may be an .svg (rasterized at its on-screen size, cached in
<edit>/graphics/cache/), a still image, a video, or brand:<name> for a file in
the brand library (~/video-use-brand, or VIDEO_USE_BRAND).

An entry using none of the new keys renders exactly as before.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

import svg_still

NEW_KEYS = {"anchor", "margin", "x", "y", "width", "height", "opacity", "fade_in", "fade_out"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
WATERMARK_DEFAULTS = {"file": "brand:logo", "anchor": "top-right", "width": 0.10, "opacity": 0.8,
                      "margin": 0.04, "from": 0, "to": None}
CAPTION_ZONE = 0.8  # graphics whose bottom edge falls below 80% of the frame meet the captions


@dataclass
class OverlayPlan:
    inputs: list[str] = field(default_factory=list)
    filters: list[str] = field(default_factory=list)
    out_label: str = "[0:v]"
    warnings: list[str] = field(default_factory=list)


def resolve_file(spec: str, edit_dir: Path) -> Path:
    if spec.startswith("brand:"):
        name = spec[len("brand:"):]
        tried = [svg_still.brand_dir() / f"{name}.svg", svg_still.brand_dir() / f"{name}.png"]
        for p in tried:
            if p.exists():
                return p
        raise FileNotFoundError(f"{spec}: not in the brand library (tried {tried[0]} and {tried[1]})")
    p = Path(spec).expanduser()
    return p if p.is_absolute() else (edit_dir / p).resolve()


def classify(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".svg":
        return "svg"
    return "image" if ext in IMAGE_EXTS else "video"


def expand_watermark(wm: dict | bool, output_duration: float) -> dict:
    merged = dict(WATERMARK_DEFAULTS)
    bj = svg_still.brand_dir() / "brand.json"
    if bj.exists():
        merged.update(json.loads(bj.read_text(encoding="utf-8")).get("watermark") or {})
    if isinstance(wm, dict):
        merged.update(wm)
    start = float(merged.pop("from") or 0)
    to = merged.pop("to")
    if to is not None and float(to) <= start:
        raise ValueError(f"watermark: to ({to}) must be after from ({start})")
    end = float(to) if to is not None else output_duration
    merged["start_in_output"] = start
    merged["duration"] = end - start
    return merged


def is_styled(entry: dict) -> bool:
    """Uses any of the placement keys (as opposed to a legacy full-frame entry)."""
    return bool(NEW_KEYS & entry.keys())


def webm_decoder(path: Path) -> str:
    """libvpx for VP8, libvpx-vp9 otherwise: the native decoders drop the alpha channel."""
    import subprocess

    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        return "libvpx" if out.stdout.strip() == "vp8" else "libvpx-vp9"
    except (OSError, subprocess.SubprocessError):
        return "libvpx-vp9"


def check_overlay_alpha(path: Path) -> None:
    """A .webm/.mov overlay must carry alpha, or it would composite as an opaque box."""
    ext = path.suffix.lower()
    if ext not in (".webm", ".mov"):
        return
    import subprocess

    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=pix_fmt:stream_tags", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    streams = json.loads(out.stdout).get("streams") or [{}]
    s = streams[0]
    if ext == ".webm":
        tags = {k.lower(): str(v) for k, v in (s.get("tags") or {}).items()}
        ok = tags.get("alpha_mode") == "1"
    else:
        pf = s.get("pix_fmt", "")
        ok = pf.startswith(("yuva", "gbra")) or pf in ("argb", "rgba", "abgr", "bgra", "rgba64le", "bgra64le")
    if not ok:
        raise RuntimeError(f"{path.name} has no alpha channel: re-render it with transparency "
                           "(HyperFrames: --format webm), or set \"opaque\": true if it is meant to be opaque")


def _px(value, frame: int) -> int | None:
    if value is None:
        return None
    v = float(value)
    return round(v * frame) if v <= 1 else round(v)


def _position(e: dict, fw: int, fh: int) -> tuple[str, str]:
    if "x" in e or "y" in e:
        return str(round(float(e.get("x", 0)))), str(round(float(e.get("y", 0))))
    m = _px(e.get("margin", 0), min(fw, fh)) or 0
    a = str(e.get("anchor", "top-left")).lower()
    x = (f"{m}" if "left" in a else f"main_w-overlay_w-{m}" if "right" in a else "(main_w-overlay_w)/2")
    y = (f"{m}" if "top" in a else f"main_h-overlay_h-{m}" if "bottom" in a else "(main_h-overlay_h)/2")
    return x, y


def _in_caption_zone(e: dict, fh: int, height_px: int | None) -> bool:
    limit = CAPTION_ZONE * fh
    if "y" in e:
        return height_px is not None and float(e["y"]) + height_px > limit
    if "x" in e:
        return False
    a = str(e.get("anchor", "top-left")).lower()
    if "bottom" in a:
        return True
    if "top" in a:
        return False
    return height_px is not None and (fh + height_px) / 2 > limit


def _rasterize_cached(svg: Path, w: int, h: int, edit_dir: Path) -> Path:
    digest = hashlib.sha1(svg.read_bytes()).hexdigest()[:10]
    out = (edit_dir / "graphics" / "cache").resolve() / f"{svg.stem}_{digest}_{w}x{h}.png"
    if not out.exists():
        svg_still.rasterize(svg, out, width=w, height=h)
    return out


def plan_overlays(overlays: list[dict], frame_w: int, frame_h: int, output_duration: float,
                  edit_dir: Path, watermark: dict | bool | None = None, subtitles: bool = False,
                  base_label: str = "[0:v]") -> OverlayPlan:
    entries = ([expand_watermark(watermark, output_duration)] if watermark else []) + list(overlays)
    plan = OverlayPlan(out_label=base_label)
    current = base_label
    i = 0
    for e in entries:
        t = float(e["start_in_output"])
        end = min(t + float(e["duration"]), output_duration)
        if end <= t:
            plan.warnings.append(f"{Path(str(e['file'])).name} skipped: its window starts at {t:.2f}s, "
                                 f"at or after the end of the video ({output_duration:.2f}s)")
            continue
        i += 1
        path = resolve_file(str(e["file"]), edit_dir)
        kind = classify(path)
        styled = kind == "svg" or is_styled(e)
        w_px, h_px = _px(e.get("width"), frame_w), _px(e.get("height"), frame_h)

        parts = [f"setpts=PTS-STARTPTS+{t}/TB"]
        shown_h = h_px
        if kind == "svg":
            sw, sh = svg_still.target_size(path, w_px, h_px)
            path, shown_h = _rasterize_cached(path, sw, sh, edit_dir), sh
        if kind in ("svg", "image"):
            plan.inputs += ["-loop", "1", "-t", f"{end - t:.3f}", "-i", str(path)]
        elif path.suffix.lower() == ".webm":
            plan.inputs += ["-c:v", webm_decoder(path), "-i", str(path)]
        else:
            plan.inputs += ["-i", str(path)]

        if styled:
            parts.append("format=rgba")
            if kind != "svg" and (w_px or h_px):
                if w_px and h_px:
                    parts.append(f"scale={w_px}:{h_px}:force_original_aspect_ratio=decrease")
                else:
                    parts.append(f"scale={w_px or -1}:{h_px or -1}")
            opacity = float(e.get("opacity", 1))
            if opacity < 1:
                parts.append(f"colorchannelmixer=aa={opacity:g}")
            fi, fo = float(e.get("fade_in", 0)), float(e.get("fade_out", 0))
            if fi > 0:
                parts.append(f"fade=t=in:st={t:.3f}:d={fi:.3f}:alpha=1")
            if fo > 0:
                parts.append(f"fade=t=out:st={end - fo:.3f}:d={fo:.3f}:alpha=1")
        plan.filters.append(f"[{i}:v]{','.join(parts)}[a{i}]")

        pos = ""
        if styled:
            x, y = _position(e, frame_w, frame_h)
            pos = f"x={x}:y={y}:"
        plan.filters.append(f"{current}[a{i}]overlay={pos}enable='between(t,{t:.3f},{end:.3f})'[v{i}]")
        current = f"[v{i}]"

        if subtitles and styled and _in_caption_zone(e, frame_h, shown_h):
            plan.warnings.append(f"{Path(str(e['file'])).name} sits in the caption zone (bottom 20%) "
                                 "while subtitles are on: check it doesn't cover them")
    plan.out_label = current
    return plan


# -------- brand library ------------------------------------------------------


def init_brand(src_files: list[Path], palette: list[str] | None, fonts: list[Path] | None) -> Path:
    """Copy the user's logos (and fonts) into the brand library and write brand.json.

    An existing brand.json is kept: only missing keys are filled in.
    """
    import shutil

    bd = svg_still.brand_dir()
    (bd / "fonts").mkdir(parents=True, exist_ok=True)
    for f in src_files:
        shutil.copy2(f, bd / Path(f).name)
    for f in fonts or []:
        shutil.copy2(f, bd / "fonts" / Path(f).name)

    bj = bd / "brand.json"
    data = json.loads(bj.read_text(encoding="utf-8")) if bj.exists() else {}
    if palette and not data.get("palette"):
        data["palette"] = list(palette)
    data.setdefault("palette", [])
    names = sorted(p.name for p in (bd / "fonts").iterdir() if p.suffix.lower() in svg_still.FONT_EXTS)
    data["fonts"] = sorted(set(data.get("fonts") or []) | set(names))
    data["font_families"] = svg_still.font_families(bd / "fonts")  # what to write in SVG font-family
    wm = data.setdefault("watermark", {})
    defaults = {k: v for k, v in WATERMARK_DEFAULTS.items() if k not in ("from", "to")}
    if src_files:
        defaults["file"] = f"brand:{Path(src_files[0]).stem}"
    for k, v in defaults.items():
        wm.setdefault(k, v)
    bj.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return bd


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="Overlay helpers")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ib = sub.add_parser("init-brand", help="Store logos, palette and fonts in the brand library")
    ib.add_argument("logos", type=Path, nargs="+", help="Logo files; the first is the default watermark")
    ib.add_argument("--palette", default=None, help='Comma-separated colours, e.g. "#112233,#ffcc00"')
    ib.add_argument("--font", type=Path, action="append", default=[], help="Font file (repeatable)")
    args = ap.parse_args()
    palette = [c.strip() for c in args.palette.split(",") if c.strip()] if args.palette else None
    bd = init_brand(args.logos, palette, args.font)
    print(f"brand library: {bd}")
    print((bd / "brand.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
