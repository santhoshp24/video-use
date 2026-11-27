"""Bring a generated (or any outside) clip into an edit so render.py can use it.

Generated clips (fal, Runway, …) arrive as short-lived URLs, in whatever size,
frame rate and aspect the model chose, and usually with no audio track. Used
as-is they break an edit in quiet ways:

  * a silent clip as an EDL range makes a segment with no audio stream, and the
    lossless concat (Hard Rule 2) then drifts or drops the audio after it;
  * a landscape clip in a vertical edit extracts at 1920x1080 next to
    1080x1920 segments, and an overlay is composited at its own size, not the
    frame's.

conform.py downloads the clip at once (links expire), keeps the original, and
writes <edit>/generated/<name>.mp4 at the edit's size and frame rate with a
48 kHz stereo track (silence when the clip had none), plus <name>.json with
where it came from (model, prompt, request id, cost) for project.md.

Usage:
    python helpers/conform.py <url-or-file> --edit-dir <edit> --like <source video>
    python helpers/conform.py <url-or-file> --edit-dir <edit> --size 1080x1920 --fps 30
        [--fit crop|pad|blur] [--name broll_city] [--trim 0:5.0]
        [--meta '{"model": "fal-ai/...", "prompt": "...", "request_id": "...", "cost_usd": 0.4}']
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import urllib.request
from fractions import Fraction
from pathlib import Path


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def probe(path: Path) -> dict:
    out = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
               "-show_format", str(path)])
    if out.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {out.stderr.strip()[:300]}")
    info = json.loads(out.stdout)
    vs = next((s for s in info["streams"] if s.get("codec_type") == "video"), None)
    if vs is None:
        raise RuntimeError(f"no video stream in {path}")
    w, h = int(vs["width"]), int(vs["height"])
    rot = 0
    for sd in vs.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = int(float(sd["rotation"]))
    if abs(rot) % 180 == 90:
        w, h = h, w
    rate = vs.get("avg_frame_rate") or vs.get("r_frame_rate") or "30/1"
    try:
        fps = Fraction(rate)
        if fps <= 0:
            raise ZeroDivisionError
    except (ValueError, ZeroDivisionError):
        fps = Fraction(30)
    return {
        "width": w, "height": h, "fps": fps,
        "duration": float(info.get("format", {}).get("duration") or 0),
        "has_audio": any(s.get("codec_type") == "audio" for s in info["streams"]),
    }


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", s).strip("_")[:60] or "clip"


def fetch(src: str, dest_dir: Path, name: str) -> Path:
    if re.match(r"^https?://", src, re.I):
        ext = Path(src.split("?", 1)[0]).suffix.lower() or ".mp4"
        if ext not in {".mp4", ".mov", ".webm", ".mkv", ".m4v", ".gif"}:
            ext = ".mp4"
        dest = dest_dir / f"{name}.orig{ext}"
        if not dest.exists():
            print(f"downloading {src[:90]}")
            req = urllib.request.Request(src, headers={"User-Agent": "video-use/conform"})
            with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
        return dest
    p = Path(src).expanduser().resolve()
    if not p.exists():
        sys.exit(f"no such file: {p}")
    dest = dest_dir / f"{name}.orig{p.suffix.lower()}"
    if not dest.exists():
        shutil.copy2(p, dest)
    return dest


def fit_filter(fit: str, w: int, h: int) -> tuple[str, str | None]:
    """Video filter (and, for blur, a filter_complex) that lands exactly on w x h."""
    if fit == "pad":
        return (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1"), None
    if fit == "blur":
        fc = (f"[0:v]split=2[bg][fg];"
              f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
              f"boxblur=luma_radius=40:luma_power=2,eq=brightness=-0.06[bgb];"
              f"[fg]scale={w}:{h}:force_original_aspect_ratio=decrease[fgs];"
              f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2,setsar=1")
        return "", fc
    # crop (default): fill the frame, trim the overflow from the centre
    return (f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"), None


def conform(src_path: Path, out: Path, w: int, h: int, fps: str, fit: str,
            trim: tuple[float, float | None] | None) -> None:
    info = probe(src_path)
    vf, fc = fit_filter(fit, w, h)
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if trim:
        cmd += ["-ss", f"{trim[0]:.3f}"]
    cmd += ["-i", str(src_path)]
    if not info["has_audio"]:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    if trim and trim[1] is not None:
        cmd += ["-t", f"{trim[1] - trim[0]:.3f}"]
    if fc:
        cmd += ["-filter_complex", f"{fc},fps={fps},format=yuv420p[v]", "-map", "[v]"]
    else:
        cmd += ["-vf", f"{vf},fps={fps},format=yuv420p", "-map", "0:v:0"]
    if info["has_audio"]:
        cmd += ["-map", "0:a:0", "-ac", "2"]
    else:
        cmd += ["-map", "1:a:0", "-shortest"]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart", str(out)]
    r = run(cmd)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {r.stderr.strip()[-600:]}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Conform a generated clip to an edit")
    ap.add_argument("source", help="URL (fal/Runway output) or local video file")
    ap.add_argument("--edit-dir", required=True, type=Path, help="<videos_dir>/edit")
    ap.add_argument("--like", type=Path, default=None,
                    help="Match this video's size and frame rate (usually a source take)")
    ap.add_argument("--size", default=None, help="WxH, e.g. 1080x1920 (overrides --like)")
    ap.add_argument("--fps", default=None, help="Frame rate, e.g. 30 or 30000/1001 (overrides --like)")
    ap.add_argument("--fit", choices=["crop", "pad", "blur"], default="crop",
                    help="Aspect mismatch: crop to fill (default), pad with black, or blurred fill")
    ap.add_argument("--name", default=None, help="Output name (default from the URL/file)")
    ap.add_argument("--trim", default=None, help="start:end seconds of the clip to keep, e.g. 0.5:4.5")
    ap.add_argument("--meta", default=None, help="JSON with model, prompt, request_id, cost_usd…")
    args = ap.parse_args()

    edit_dir = args.edit_dir.resolve()
    gen_dir = edit_dir / "generated"
    gen_dir.mkdir(parents=True, exist_ok=True)

    if args.like:
        ref = probe(args.like.resolve())
        w, h, fps = ref["width"], ref["height"], ref["fps"]
        # render.py scales sources to 1080 on the short side; match that.
        short = min(w, h)
        if short > 1080:
            k = 1080 / short
            w, h = int(round(w * k / 2) * 2), int(round(h * k / 2) * 2)
    else:
        w = h = 0
        fps = Fraction(30)
    if args.size:
        m = re.match(r"^(\d+)x(\d+)$", args.size)
        if not m:
            sys.exit("--size must look like 1080x1920")
        w, h = int(m.group(1)), int(m.group(2))
    if args.fps:
        fps = Fraction(args.fps)
    if not w or not h:
        sys.exit("give --like <video> or --size WxH")
    fps_s = f"{fps.numerator}/{fps.denominator}" if fps.denominator != 1 else str(fps.numerator)

    base = args.name or slug(Path(args.source.split("?", 1)[0]).stem)
    name = slug(base)
    out = gen_dir / f"{name}.mp4"
    n = 2
    while out.exists():
        out = gen_dir / f"{name}_{n}.mp4"
        n += 1
    name = out.stem

    trim = None
    if args.trim:
        a, _, b = args.trim.partition(":")
        trim = (float(a or 0), float(b) if b else None)

    orig = fetch(args.source, gen_dir, name)
    src_info = probe(orig)
    conform(orig, out, w, h, fps_s, args.fit, trim)
    got = probe(out)

    meta = {}
    if args.meta:
        try:
            meta = json.loads(args.meta)
        except json.JSONDecodeError as e:
            sys.exit(f"--meta is not valid JSON: {e}")
    record = {
        "file": str(out),
        "original": str(orig),
        "source": args.source,
        "conformed": dt.datetime.now().isoformat(timespec="seconds"),
        "from": {"size": f"{src_info['width']}x{src_info['height']}",
                 "fps": str(src_info["fps"]), "duration": src_info["duration"],
                 "had_audio": src_info["has_audio"]},
        "to": {"size": f"{got['width']}x{got['height']}", "fps": str(got["fps"]),
               "duration": round(got["duration"], 3), "fit": args.fit},
        "generation": meta,
    }
    (gen_dir / f"{name}.json").write_text(json.dumps(record, indent=2, ensure_ascii=False),
                                          encoding="utf-8")
    print(f"{out}  {got['width']}x{got['height']} @ {got['fps']}  {got['duration']:.2f}s  "
          f"audio: {'kept' if src_info['has_audio'] else 'silent track added'}")


if __name__ == "__main__":
    main()
