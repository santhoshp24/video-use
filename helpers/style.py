"""Learn an editing style from reference videos, then check an edit against it.

A *style* is a folder in the styles library:

    <styles_dir>/<name>/
    ├── profile.md          ← the rules, written by the agent from measurements + frames;
    │                         the user's corrections are folded back in here
    ├── render.json         ← machine settings render.py applies (caption chunking/case/look)
    ├── measurements.json   ← aggregate numbers across all references (rewritten by `learn`)
    └── references/<id>/
        ├── source.mp4      ← downloaded reference (study only, never used in an edit)
        ├── analysis.json   ← per-reference measurements
        ├── shots.jpg       ← one frame per shot, labelled with time + cut type
        ├── hook.jpg        ← first 3 seconds, 6 frames
        └── transcripts/    ← cached Scribe transcript (same cache as transcribe.py)

styles_dir resolves: --styles-dir  >  $VIDEO_USE_STYLES  >  ~/video-use-styles

What is measured (numbers, not taste):
  pacing     shot lengths, cuts per minute, first cut time
  cut types  punch-in / punch-out (same framing, scaled), jump (same setup), new shot
  speech     words per second, gaps between kept words, long-pause share, fillers,
             time to first word, first and last line (hook / ending)
  audio      integrated loudness, music-bed level under speech, audio accents on cuts
  format     duration, resolution, aspect, fps

What is NOT measured and must be read from shots.jpg / hook.jpg: caption font,
colour, position, words on screen, text overlays, B-roll, transitions, grade.
Cut types and audio accents are heuristics: confirm on the frames.

Usage:
    python helpers/style.py learn <name> <url-or-file> [<url-or-file> ...]
        [--cookies-from-browser chrome] [--no-transcribe] [--language en]
    python helpers/style.py check <name> <rendered.mp4> [--transcript t.json | --transcribe]
    python helpers/style.py list
    python helpers/style.py show <name>
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

HELPERS = Path(__file__).resolve().parent
sys.path.insert(0, str(HELPERS))

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}
FILLERS = {"um", "uh", "erm", "uhm", "hmm", "mm", "ah", "er"}

# Defaults mirror render.py's shipped caption style, so a fresh profile renders
# exactly like video-use does today until the agent changes it.
DEFAULT_RENDER = {
    "captions": {
        "chunk_words": 2,
        "chunk_max_words": 3,
        "chunk_min_s": 0.35,
        "chunk_pause_s": 0.3,
        "case": "upper",
        "force_style": (
            "FontName=Helvetica,FontSize=18,Bold=1,"
            "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BackColour=&H00000000,"
            "BorderStyle=1,Outline=2,Shadow=0,"
            "Alignment=2,MarginV=90"
        ),
    }
}

# Metrics compared by `check`, with a plain-English label and unit.
COMPARE = [
    ("duration_s", "Length", "s"),
    ("median_shot_s", "Median shot length", "s"),
    ("cuts_per_min", "Cuts per minute", ""),
    ("first_cut_s", "First cut at", "s"),
    ("punch_in_share", "Cuts that are punch-ins", "%"),
    ("jump_share", "Cuts that are jump cuts", "%"),
    ("words_per_s", "Words per second", ""),
    ("median_word_gap_s", "Median gap between words", "s"),
    ("long_pause_share", "Gaps over 0.4s", "%"),
    ("hook_first_word_s", "First word at", "s"),
    ("music_bed_rel_db", "Music bed vs speech", "dB"),
    ("cut_onset_ratio", "Audio accent on cuts (x baseline)", ""),
    ("integrated_lufs", "Loudness", "LUFS"),
]


# -------- Paths --------------------------------------------------------------


def styles_dir(arg: str | None = None) -> Path:
    if arg:
        return Path(arg).expanduser().resolve()
    env = os.environ.get("VIDEO_USE_STYLES")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / "video-use-styles").resolve()


def resolve_style(name_or_path: str, sdir: Path | None = None) -> Path:
    """A style name in the library, or a path to a style folder / its render.json."""
    p = Path(name_or_path).expanduser()
    if p.is_file():
        return p.resolve().parent
    if p.is_dir() and ((p / "render.json").exists() or (p / "profile.md").exists()):
        return p.resolve()
    d = (sdir or styles_dir()) / name_or_path
    if not d.exists():
        raise FileNotFoundError(f"style not found: {name_or_path} (looked in {d.parent})")
    return d


def load_render_settings(name_or_path: str, sdir: Path | None = None) -> dict:
    """render.json of a style, with any missing keys filled from the defaults.

    Imported by render.py for --style / the EDL "style" field.
    """
    d = resolve_style(name_or_path, sdir)
    data = {}
    rj = d / "render.json"
    if rj.exists():
        data = json.loads(rj.read_text(encoding="utf-8"))
    caps = dict(DEFAULT_RENDER["captions"])
    caps.update(data.get("captions") or {})
    out = dict(data)
    out["captions"] = caps
    return out


# -------- Probe / fetch ------------------------------------------------------


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def probe(video: Path) -> dict:
    out = run([
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(video),
    ])
    if out.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {video}: {out.stderr.strip()[:300]}")
    info = json.loads(out.stdout)
    vs = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    if vs is None:
        raise RuntimeError(f"no video stream in {video}")
    has_audio = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
    w, h = int(vs["width"]), int(vs["height"])
    rot = 0
    for sd in vs.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = int(float(sd["rotation"]))
    rot = int(vs.get("tags", {}).get("rotate", rot) or 0)
    if abs(rot) % 180 == 90:
        w, h = h, w
    num, _, den = (vs.get("avg_frame_rate") or vs.get("r_frame_rate") or "30/1").partition("/")
    try:
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 30.0
    if not (1 <= fps <= 240):
        fps = 30.0
    duration = float(info.get("format", {}).get("duration") or vs.get("duration") or 0)
    return {"width": w, "height": h, "fps": round(fps, 3), "duration_s": round(duration, 3),
            "has_audio": has_audio}


def is_url(s: str) -> bool:
    return bool(re.match(r"^https?://", s, re.I))


def ref_id_for(src: str) -> str:
    if is_url(src):
        m = re.search(r"/(?:p|reel|reels|shorts|video)/([A-Za-z0-9_-]+)", src)
        if m:
            return m.group(1)
        m = re.search(r"[?&]v=([A-Za-z0-9_-]+)", src)
        if m:
            return m.group(1)
        return re.sub(r"[^A-Za-z0-9_-]+", "_", src.split("://", 1)[1])[:60].strip("_")
    return re.sub(r"[^A-Za-z0-9_-]+", "_", Path(src).stem)[:60]


def download(url: str, dest: Path, cookies_from_browser: str | None) -> tuple[Path, dict]:
    """yt-dlp into dest/source.<ext>. Cached: an existing download is reused."""
    existing = [p for p in dest.glob("source.*") if p.suffix.lower() in VIDEO_EXT]
    info_path = dest / "source.info.json"
    if existing:
        meta = json.loads(info_path.read_text(encoding="utf-8")) if info_path.exists() else {}
        return existing[0], meta

    base = [sys.executable, "-m", "yt_dlp"]
    if run(base + ["--version"]).returncode != 0:
        if shutil.which("yt-dlp"):
            base = ["yt-dlp"]
        else:
            sys.exit("yt-dlp is not installed. Run: uv pip install yt-dlp  (or pip install yt-dlp)")
    cmd = base + [
        "--no-playlist", "--no-progress",
        "-f", "bv*[height<=1920]+ba/b[height<=1920]/bv*+ba/b",
        "--merge-output-format", "mp4",
        "--write-info-json",
        "-o", str(dest / "source.%(ext)s"),
    ]
    if cookies_from_browser:
        cmd += ["--cookies-from-browser", cookies_from_browser]
    cmd.append(url)
    print(f"  downloading {url}", flush=True)
    out = run(cmd)
    if out.returncode != 0:
        hint = ""
        if "login" in out.stderr.lower() or "cookies" in out.stderr.lower() or "instagram" in url:
            hint = ("\n  Instagram often needs a signed-in session: add "
                    "--cookies-from-browser chrome (or firefox/edge), or save the reel and "
                    "pass the file path instead.")
        raise RuntimeError(f"yt-dlp failed for {url}:\n{out.stderr.strip()[-600:]}{hint}")
    vids = [p for p in dest.glob("source.*") if p.suffix.lower() in VIDEO_EXT]
    if not vids:
        raise RuntimeError(f"yt-dlp finished but no video file landed in {dest}")
    meta = {}
    if info_path.exists():
        full = json.loads(info_path.read_text(encoding="utf-8"))
        meta = {k: full.get(k) for k in ("title", "uploader", "webpage_url", "duration", "description")}
        info_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return vids[0], meta


# -------- Visual: cuts and cut types ----------------------------------------


def decode_gray(video: Path, duration: float, fps: float, width: int = 128) -> tuple[np.ndarray, float]:
    """Small grayscale frames for cut detection. Caps total frames at ~6000."""
    sample_fps = min(fps, 30.0, max(2.0, 6000.0 / max(duration, 1.0)))
    # Decode once to learn the auto-rotated size, then scale to a fixed width.
    tmp = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video), "-frames:v", "1",
         "-vf", f"scale={width}:-2,format=gray", "-f", "rawvideo", "-"],
        capture_output=True,
    )
    if tmp.returncode != 0 or not tmp.stdout:
        raise RuntimeError(f"could not decode frames of {video}: {tmp.stderr.decode()[-300:]}")
    height = len(tmp.stdout) // width
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video),
         "-vf", f"fps={sample_fps},scale={width}:{height},format=gray",
         "-f", "rawvideo", "-"],
        capture_output=True,
    )
    raw = np.frombuffer(proc.stdout, dtype=np.uint8)
    n = raw.size // (width * height)
    return raw[: n * width * height].reshape(n, height, width), sample_fps


def _crop_scale(img: np.ndarray, s: float, ox: float, oy: float) -> np.ndarray:
    """Centre-ish crop of 1/s of the frame (offset by ox, oy fractions), resized back."""
    h, w = img.shape
    ch, cw = h / s, w / s
    cx = w / 2 + ox * w
    cy = h / 2 + oy * h
    x0 = min(max(cx - cw / 2, 0), w - cw)
    y0 = min(max(cy - ch / 2, 0), h - ch)
    im = Image.fromarray(img).crop((x0, y0, x0 + cw, y0 + ch)).resize((w, h), Image.BILINEAR)
    return np.asarray(im, dtype=np.float32)


def classify_cut(a: np.ndarray, b: np.ndarray, mad: float, hist_d: float) -> tuple[str, float | None]:
    """punch_in / punch_out (same shot rescaled), jump (same setup), or cut (new shot)."""
    af, bf = a.astype(np.float32), b.astype(np.float32)
    best = ("cut", None, mad)
    for s in (1.1, 1.18, 1.25, 1.33, 1.45, 1.6):
        for ox in (-0.08, 0.0, 0.08):
            for oy in (-0.1, -0.05, 0.0, 0.05):
                d_in = float(np.mean(np.abs(_crop_scale(a, s, ox, oy) - bf)))
                if d_in < best[2]:
                    best = ("punch_in", s, d_in)
                d_out = float(np.mean(np.abs(_crop_scale(b, s, ox, oy) - af)))
                if d_out < best[2]:
                    best = ("punch_out", s, d_out)
    kind, scale, d = best
    if kind != "cut" and d < 0.55 * mad and d < 16:
        return kind, scale
    if hist_d < 0.25 and mad < 24:
        return "jump", None
    return "cut", None


def detect_cuts(frames: np.ndarray, sample_fps: float) -> list[dict]:
    n = len(frames)
    if n < 3:
        return []
    f = frames.astype(np.int16)
    mad = np.concatenate([[0.0], np.mean(np.abs(np.diff(f, axis=0)), axis=(1, 2))])
    hists = np.stack([np.histogram(fr, bins=32, range=(0, 256))[0] for fr in frames]).astype(np.float64)
    hists /= hists.sum(axis=1, keepdims=True)
    hist_d = np.concatenate([[0.0], 0.5 * np.abs(np.diff(hists, axis=0)).sum(axis=1)])

    win = max(3, int(round(0.5 * sample_fps)))
    cands = []
    for i in range(1, n):
        lo, hi = max(1, i - win), min(n, i + win + 1)
        neigh = np.concatenate([mad[lo:i], mad[i + 1:hi]])
        base = float(np.median(neigh)) if neigh.size else 0.0
        if (mad[i] > 9 and mad[i] > 3.0 * base + 2.5) or hist_d[i] > 0.5:
            cands.append(i)

    # One cut per 0.15s: keep the strongest of a cluster.
    min_gap = max(1, int(round(0.15 * sample_fps)))
    picked: list[int] = []
    for i in cands:
        if picked and i - picked[-1] <= min_gap:
            if mad[i] > mad[picked[-1]]:
                picked[-1] = i
        else:
            picked.append(i)

    cuts = []
    for i in picked:
        kind, scale = classify_cut(frames[i - 1], frames[i], float(mad[i]), float(hist_d[i]))
        cuts.append({"t": round(i / sample_fps, 3), "type": kind,
                     "scale": round(scale, 2) if scale else None,
                     "mad": round(float(mad[i]), 1), "hist_d": round(float(hist_d[i]), 3)})
    return cuts


def pct(values: list[float], q: float) -> float | None:
    return round(float(np.percentile(values, q)), 3) if values else None


def pacing_metrics(cuts: list[dict], duration: float) -> tuple[dict, list[tuple[float, float]]]:
    bounds = [0.0] + [c["t"] for c in cuts] + [duration]
    shots = [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1) if bounds[i + 1] > bounds[i]]
    lens = [b - a for a, b in shots]
    n_cuts = len(cuts)
    kinds = [c["type"] for c in cuts]
    scales = [c["scale"] for c in cuts if c["type"] == "punch_in" and c["scale"]]
    m = {
        "shots": len(shots),
        "cuts": n_cuts,
        "cuts_per_min": round(n_cuts / duration * 60, 2) if duration else None,
        "median_shot_s": pct(lens, 50),
        "mean_shot_s": round(float(np.mean(lens)), 3) if lens else None,
        "p10_shot_s": pct(lens, 10),
        "p90_shot_s": pct(lens, 90),
        "first_cut_s": cuts[0]["t"] if cuts else None,
        "punch_in_share": round(kinds.count("punch_in") / n_cuts, 3) if n_cuts else None,
        "punch_out_share": round(kinds.count("punch_out") / n_cuts, 3) if n_cuts else None,
        "jump_share": round(kinds.count("jump") / n_cuts, 3) if n_cuts else None,
        "new_shot_share": round(kinds.count("cut") / n_cuts, 3) if n_cuts else None,
        "median_punch_scale": pct(scales, 50),
    }
    return m, shots


# -------- Speech -------------------------------------------------------------


def get_transcript(video: Path, ref_dir: Path, language: str | None) -> dict | None:
    try:
        from transcribe import load_api_key, transcribe_one  # same directory
    except Exception as e:  # pragma: no cover
        print(f"  transcript skipped: {e}")
        return None
    cached = ref_dir / "transcripts" / f"{video.stem}.json"
    if not cached.exists():
        try:
            key = load_api_key()
        except SystemExit:
            print("  transcript skipped: no ELEVENLABS_API_KEY (speech metrics will be empty)")
            return None
        try:
            transcribe_one(video, ref_dir, key, language=language, verbose=False)
        except Exception as e:
            print(f"  transcript skipped: {e}")
            return None
    return json.loads(cached.read_text(encoding="utf-8"))


def speech_metrics(transcript: dict | None) -> tuple[dict, list[dict]]:
    empty = {k: None for k in ("words", "words_per_s", "median_word_gap_s", "p90_word_gap_s",
                               "long_pause_share", "filler_count", "hook_first_word_s",
                               "hook_line", "last_line")}
    if not transcript:
        return empty, []
    words = [w for w in transcript.get("words", [])
             if w.get("type") == "word" and w.get("start") is not None and w.get("end") is not None
             and (w.get("text") or "").strip()]
    if not words:
        return empty, []
    gaps = [max(0.0, words[i + 1]["start"] - words[i]["end"]) for i in range(len(words) - 1)]
    span = words[-1]["end"] - words[0]["start"]
    texts = [w["text"].strip() for w in words]

    def line(ws: list[str]) -> str:
        out = []
        for t in ws:
            out.append(t)
            if t[-1:] in ".?!" or len(out) >= 16:
                break
        return " ".join(out)

    last = []
    for t in reversed(texts[:-1]):
        if t[-1:] in ".?!":
            break
        last.insert(0, t)
    last.append(texts[-1])
    m = {
        "words": len(words),
        "words_per_s": round(len(words) / span, 2) if span > 0 else None,
        "median_word_gap_s": pct(gaps, 50),
        "p90_word_gap_s": pct(gaps, 90),
        "long_pause_share": round(sum(g > 0.4 for g in gaps) / len(gaps), 3) if gaps else None,
        "filler_count": sum(re.sub(r"[^a-z]", "", t.lower()) in FILLERS for t in texts),
        "hook_first_word_s": round(words[0]["start"], 3),
        "hook_line": line(texts),
        "last_line": " ".join(last[-16:]),
    }
    return m, words


# -------- Audio --------------------------------------------------------------


def audio_metrics(video: Path, duration: float, words: list[dict], cuts: list[dict],
                  shots: list[tuple[float, float]]) -> dict:
    m = {"integrated_lufs": None, "music_bed_rel_db": None, "gap_level_dbfs": None,
         "cut_onset_ratio": None}
    out = run(["ffmpeg", "-nostats", "-i", str(video), "-af", "ebur128", "-f", "null", "-"])
    found = re.findall(r"I:\s+(-?\d+(?:\.\d+)?) LUFS", out.stderr)
    if found:
        m["integrated_lufs"] = float(found[-1])

    try:
        import librosa
        import soundfile as sf
    except Exception:
        return m
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "a.wav"
        r = run(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-vn", "-ac", "1",
                 "-ar", "22050", "-c:a", "pcm_s16le", str(wav)])
        if r.returncode != 0 or not wav.exists():
            return m
        y, sr = sf.read(str(wav), dtype="float32")
    if y.size < sr:
        return m
    hop = 512
    rms = librosa.feature.rms(y=y, frame_length=2048, hop_length=hop)[0]
    t = librosa.frames_to_time(np.arange(len(rms)), sr=sr, hop_length=hop)
    db = 20 * np.log10(np.maximum(rms, 1e-6))

    if words:
        speech = np.zeros_like(t, dtype=bool)
        near = np.zeros_like(t, dtype=bool)
        for w in words:
            speech |= (t >= w["start"]) & (t <= w["end"])
            near |= (t >= w["start"] - 0.15) & (t <= w["end"] + 0.15)
        gap = ~near
        frame_s = hop / sr
        if gap.sum() * frame_s >= 1.0 and speech.sum() * frame_s >= 1.0:
            g = float(np.median(db[gap]))
            s = float(np.median(db[speech]))
            m["gap_level_dbfs"] = round(g, 1)
            # Below -55 dBFS the gaps are effectively silent: no music bed.
            m["music_bed_rel_db"] = round(g - s, 1) if g > -55 else None

    if len(cuts) >= 3:
        onset = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop)
        ot = librosa.frames_to_time(np.arange(len(onset)), sr=sr, hop_length=hop)

        def peak(at: float) -> float:
            sel = (ot >= at - 0.12) & (ot <= at + 0.12)
            return float(onset[sel].max()) if sel.any() else 0.0

        at_cuts = [peak(c["t"]) for c in cuts]
        controls = [peak((a + b) / 2) for a, b in shots if b - a > 0.6]
        if controls and np.mean(controls) > 0:
            m["cut_onset_ratio"] = round(float(np.mean(at_cuts) / np.mean(controls)), 2)
    return m


# -------- Frames for the agent to look at -----------------------------------


def _font(size: int) -> ImageFont.ImageFont:
    for p in ("arial.ttf", "DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
              "/System/Library/Fonts/Helvetica.ttc", "C:/Windows/Fonts/arial.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def grab_frame(video: Path, t: float, width: int) -> Image.Image | None:
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", str(video), "-frames:v", "1",
         "-vf", f"scale={width}:-2", "-f", "image2pipe", "-vcodec", "png", "-"],
        capture_output=True,
    )
    if r.returncode != 0 or not r.stdout:
        return None
    from io import BytesIO
    return Image.open(BytesIO(r.stdout)).convert("RGB")


def contact_sheet(video: Path, items: list[tuple[float, str]], out: Path, cols: int, width: int) -> None:
    tiles = []
    for t, label in items:
        im = grab_frame(video, t, width)
        if im is None:
            continue
        bar = 26
        tile = Image.new("RGB", (im.width, im.height + bar), (18, 18, 18))
        tile.paste(im, (0, bar))
        ImageDraw.Draw(tile).text((6, 4), label, fill=(240, 240, 240), font=_font(15))
        tiles.append(tile)
    if not tiles:
        return
    tw, th = tiles[0].size
    rows = math.ceil(len(tiles) / cols)
    sheet = Image.new("RGB", (cols * tw + (cols - 1) * 4, rows * th + (rows - 1) * 4), (0, 0, 0))
    for i, tile in enumerate(tiles):
        sheet.paste(tile.resize((tw, th)), ((i % cols) * (tw + 4), (i // cols) * (th + 4)))
    sheet.save(out, quality=85)


def write_sheets(video: Path, dest: Path, shots: list[tuple[float, float]], cuts: list[dict],
                 meta: dict) -> None:
    portrait = meta["height"] > meta["width"]
    width = 240 if portrait else 360
    starts = {c["t"]: c for c in cuts}
    picks = shots if len(shots) <= 24 else [shots[round(i * (len(shots) - 1) / 23)] for i in range(24)]
    items = []
    for k, (a, b) in enumerate(picks, start=1):
        c = starts.get(round(a, 3))
        kind = "start" if c is None else (f"{c['type']} {c['scale']}x" if c["scale"] else c["type"])
        items.append(((a + b) / 2, f"{a:5.1f}s  {b - a:.1f}s  {kind}"))
    contact_sheet(video, items, dest / "shots.jpg", cols=6 if portrait else 4, width=width)
    hook = [(t, f"{t:.1f}s") for t in (0.05, 0.5, 1.0, 1.5, 2.0, 2.7) if t < meta["duration_s"]]
    contact_sheet(video, hook, dest / "hook.jpg", cols=6 if portrait else 3, width=width)


# -------- Analyse one video --------------------------------------------------


def analyze(video: Path, work_dir: Path, transcript: dict | None | bool, language: str | None,
            sheets: bool = True) -> dict:
    """transcript: a dict to use, True to fetch/cache via Scribe, False/None to skip."""
    meta = probe(video)
    print(f"  {video.name}: {meta['width']}x{meta['height']} {meta['fps']}fps {meta['duration_s']}s",
          flush=True)
    frames, sfps = decode_gray(video, meta["duration_s"], meta["fps"])
    cuts = detect_cuts(frames, sfps)
    del frames
    pacing, shots = pacing_metrics(cuts, meta["duration_s"])

    tr = transcript if isinstance(transcript, dict) else (
        get_transcript(video, work_dir, language) if transcript and meta["has_audio"] else None)
    speech, words = speech_metrics(tr)
    audio = audio_metrics(video, meta["duration_s"], words, cuts, shots) if meta["has_audio"] else {}
    if sheets:
        write_sheets(video, work_dir, shots, cuts, meta)

    w, h = meta["width"], meta["height"]
    g = math.gcd(w, h) or 1
    fmt = {"duration_s": meta["duration_s"], "resolution": f"{w}x{h}", "aspect": f"{w // g}:{h // g}",
           "fps": meta["fps"], "has_audio": meta["has_audio"]}
    return {"format": fmt, "pacing": pacing, "speech": speech, "audio": audio, "cuts": cuts}


def flat(a: dict) -> dict:
    out = {}
    for sec in ("format", "pacing", "speech", "audio"):
        for k, v in (a.get(sec) or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                out[k] = v
    return out


# -------- learn --------------------------------------------------------------


MEASURED_START = "<!-- measured:start (rewritten by style.py learn; edit outside this block) -->"
MEASURED_END = "<!-- measured:end -->"


def fmt_v(v, unit: str = "") -> str:
    if v is None:
        return "n/a"
    if unit == "%":
        return f"{v * 100:.0f}%"
    return f"{v:g}{(' ' + unit) if unit and unit != '' else ''}"


def measured_block(agg: dict, refs: list[dict]) -> str:
    def rng(k, unit=""):
        a = agg.get(k)
        if not a:
            return "n/a"
        if a["n"] == 1 or a["min"] == a["max"]:
            return fmt_v(a["median"], unit)
        return f"{fmt_v(a['median'], unit)} (range {fmt_v(a['min'], unit)}–{fmt_v(a['max'], unit)})"

    lines = [MEASURED_START,
             f"_From {len(refs)} reference(s), measured {dt.date.today().isoformat()}. "
             "Medians across references; ranges show the spread._", ""]
    for key, label, unit in COMPARE:
        lines.append(f"- {label}: {rng(key, unit)}")
    lines.append("")
    lines.append("Per reference (hook line → last line):")
    for r in refs:
        s = r["analysis"]["speech"]
        title = (r.get("meta") or {}).get("title") or r["id"]
        lines.append(f"- `{r['id']}` {title[:60]}: “{s.get('hook_line') or '—'}” → "
                     f"“{s.get('last_line') or '—'}”")
    lines.append(MEASURED_END)
    return "\n".join(lines)


PROFILE_TEMPLATE = """# Style: {name}

**Summary:** _(one line: what this style feels like and when to use it)_

**Use for:** _(content types this fits)_
**Not for:** _(where it would be wrong)_

## Measured (from the references)

{measured}

## Rules for the edit

Write each rule as a concrete instruction with a number where one exists, from the
measurements above AND from looking at `references/*/shots.jpg` and `hook.jpg`.
Delete the guidance lines in italics once filled.

### Pacing and cuts
- _e.g. cut every ~2.4s; never hold a talking shot longer than 4s; remove every pause over 0.25s_

### Zooms and framing
- _e.g. punch in ~1.25x on the key line of each beat, back out on the next sentence_

### Captions
- _font, weight, colour, outline/box, position, words on screen, case, highlight word_
- _mirror chunking/case/look in render.json_

### Text, B-roll and graphics
- _on-screen titles, B-roll over long explanations, stickers/emoji, motion graphics engine_

### Sound
- _music bed level vs speech, whooshes/hits on which events, how the video ends audio-wise_

### Structure
- _hook in first N seconds (what kind), beats, ending (hook/loop/CTA, never a goodbye)_

### Grade and format
- _aspect, resolution, look_

## Corrections from the user

_Fold each correction into the rules above, then log it here._

## Changelog
- {date}: created from {n} reference(s)
"""


def aggregate(refs: list[dict]) -> dict:
    keys: dict[str, list[float]] = {}
    for r in refs:
        for k, v in flat(r["analysis"]).items():
            keys.setdefault(k, []).append(float(v))
    return {k: {"median": round(float(np.median(v)), 3), "min": round(min(v), 3),
                "max": round(max(v), 3), "n": len(v)} for k, v in keys.items()}


def load_refs(style: Path) -> list[dict]:
    refs = []
    for a in sorted((style / "references").glob("*/analysis.json")):
        refs.append(json.loads(a.read_text(encoding="utf-8")))
    return refs


def cmd_learn(args) -> None:
    sdir = styles_dir(args.styles_dir)
    style = sdir / args.name
    (style / "references").mkdir(parents=True, exist_ok=True)
    print(f"style: {style}")

    for src in args.sources:
        rid = ref_id_for(src)
        dest = style / "references" / rid
        dest.mkdir(parents=True, exist_ok=True)
        print(f"reference {rid}", flush=True)
        meta: dict = {}
        try:
            if is_url(src):
                video, meta = download(src, dest, args.cookies_from_browser)
            else:
                video = Path(src).expanduser().resolve()
                if not video.exists():
                    raise FileNotFoundError(f"no such file: {video}")
            analysis = analyze(video, dest, transcript=not args.no_transcribe,
                               language=args.language)
        except Exception as e:
            print(f"  FAILED: {e}")
            continue
        record = {"id": rid, "source": src, "video": str(video), "meta": meta,
                  "analyzed": dt.datetime.now().isoformat(timespec="seconds"),
                  "analysis": analysis}
        (dest / "analysis.json").write_text(json.dumps(record, indent=2, ensure_ascii=False),
                                            encoding="utf-8")
        p, s = analysis["pacing"], analysis["speech"]
        print(f"  shots {p['shots']}, median {p['median_shot_s']}s, {p['cuts_per_min']} cuts/min, "
              f"punch-ins {fmt_v(p['punch_in_share'], '%')}, words/s {s['words_per_s']}")

    refs = load_refs(style)
    if not refs:
        sys.exit("no reference could be analysed")
    agg = aggregate(refs)
    (style / "measurements.json").write_text(json.dumps(
        {"style": args.name, "updated": dt.datetime.now().isoformat(timespec="seconds"),
         "references": [{"id": r["id"], "source": r["source"], "title": (r.get("meta") or {}).get("title")}
                        for r in refs],
         "aggregate": agg}, indent=2, ensure_ascii=False), encoding="utf-8")

    block = measured_block(agg, refs)
    prof = style / "profile.md"
    if prof.exists():
        text = prof.read_text(encoding="utf-8")
        if MEASURED_START in text and MEASURED_END in text:
            pre = text.split(MEASURED_START)[0]
            post = text.split(MEASURED_END, 1)[1]
            text = pre + block + post
        else:
            text += "\n\n## Measured (from the references)\n\n" + block + "\n"
        text = text.rstrip() + f"\n- {dt.date.today().isoformat()}: measurements refreshed " \
                               f"({len(refs)} reference(s))\n"
        prof.write_text(text, encoding="utf-8")
    else:
        prof.write_text(PROFILE_TEMPLATE.format(name=args.name, measured=block,
                                                date=dt.date.today().isoformat(), n=len(refs)),
                        encoding="utf-8")
    rj = style / "render.json"
    if not rj.exists():
        rj.write_text(json.dumps(DEFAULT_RENDER, indent=2), encoding="utf-8")

    print(f"\nmeasurements → {style / 'measurements.json'}")
    print(f"profile      → {prof}")
    print("next: look at references/*/shots.jpg and hook.jpg, then write the rules in profile.md "
          "and set captions in render.json")


# -------- check --------------------------------------------------------------


def cmd_check(args) -> None:
    style = resolve_style(args.name, styles_dir(args.styles_dir))
    mpath = style / "measurements.json"
    if not mpath.exists():
        sys.exit(f"{style.name} has no measurements yet — run learn first")
    agg = json.loads(mpath.read_text(encoding="utf-8"))["aggregate"]
    video = Path(args.video).resolve()
    work = Path(args.out_dir).resolve() if args.out_dir else video.parent / "verify" / f"style_check_{video.stem}"
    work.mkdir(parents=True, exist_ok=True)
    transcript: dict | bool | None = None
    if args.transcript:
        transcript = json.loads(Path(args.transcript).read_text(encoding="utf-8"))
    elif args.transcribe:
        transcript = True
    a = analyze(video, work, transcript, args.language, sheets=True)
    mine = flat(a)

    rows = ["| Metric | Style target | This edit | |", "|---|---|---|---|"]
    off = []
    for key, label, unit in COMPARE:
        tgt = agg.get(key)
        v = mine.get(key)
        if not tgt:
            continue
        lo, hi = tgt["min"], tgt["max"]
        pad = max(abs(tgt["median"]) * 0.15, (hi - lo) * 0.15, 1e-9)
        if key in ("punch_in_share", "jump_share", "long_pause_share"):
            pad = max(pad, 0.08)
        if key == "cut_onset_ratio":
            pad = max(pad, 0.5)  # a rough heuristic: only flag big misses
        if key == "duration_s":
            verdict = "—"  # length is the user's call, shown for reference
        elif v is None:
            verdict = "not measured"
        elif v < lo - pad:
            verdict = "LOW"
        elif v > hi + pad:
            verdict = "HIGH"
        else:
            verdict = "ok"
        if verdict in ("LOW", "HIGH"):
            off.append(label)
        target = fmt_v(tgt["median"], unit) if lo == hi else \
            f"{fmt_v(tgt['median'], unit)} ({fmt_v(lo, unit)}–{fmt_v(hi, unit)})"
        rows.append(f"| {label} | {target} | {fmt_v(v, unit)} | {verdict} |")
    report = "\n".join(rows)
    (work / "style_check.json").write_text(json.dumps(
        {"style": style.name, "video": str(video), "analysis": a, "off_target": off}, indent=2),
        encoding="utf-8")
    (work / "style_check.md").write_text(f"# {video.name} vs style {style.name}\n\n{report}\n",
                                         encoding="utf-8")
    print(f"\n{video.name} vs style '{style.name}'\n")
    print(report)
    print(f"\noff target: {', '.join(off) if off else 'nothing'}")
    print(f"frames: {work / 'shots.jpg'}  report: {work / 'style_check.md'}")


# -------- list / show --------------------------------------------------------


def cmd_list(args) -> None:
    sdir = styles_dir(args.styles_dir)
    if not sdir.exists():
        print(f"no styles yet ({sdir})")
        return
    found = False
    for d in sorted(p for p in sdir.iterdir() if p.is_dir()):
        prof = d / "profile.md"
        summary = ""
        if prof.exists():
            m = re.search(r"\*\*Summary:\*\*\s*(.+)", prof.read_text(encoding="utf-8"))
            summary = m.group(1).strip() if m else ""
        n = len(list((d / "references").glob("*/analysis.json")))
        print(f"{d.name:24s} {n} ref(s)  {summary}")
        found = True
    if not found:
        print(f"no styles yet ({sdir})")


def cmd_show(args) -> None:
    style = resolve_style(args.name, styles_dir(args.styles_dir))
    print(f"# folder: {style}\n")
    prof = style / "profile.md"
    print(prof.read_text(encoding="utf-8") if prof.exists() else "(no profile.md)")
    print("\n# render.json")
    print(json.dumps(load_render_settings(str(style)), indent=2))


def main() -> None:
    ap = argparse.ArgumentParser(description="Learn an editing style from reference videos")
    ap.add_argument("--styles-dir", default=None, help="Styles library (default $VIDEO_USE_STYLES or ~/video-use-styles)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("learn", help="Download + measure references, create/refresh the style")
    p.add_argument("name")
    p.add_argument("sources", nargs="+", help="URLs (Instagram/TikTok/YouTube…) or local video files")
    p.add_argument("--cookies-from-browser", default=None,
                   help="Pass to yt-dlp for sites that need sign-in, e.g. chrome, edge, firefox")
    p.add_argument("--no-transcribe", action="store_true", help="Skip Scribe (no speech metrics)")
    p.add_argument("--language", default=None)
    p.set_defaults(func=cmd_learn)

    p = sub.add_parser("check", help="Measure a rendered edit against a style")
    p.add_argument("name")
    p.add_argument("video")
    p.add_argument("--transcript", default=None, help="Scribe JSON of the rendered video, if you have one")
    p.add_argument("--transcribe", action="store_true", help="Transcribe the rendered video with Scribe")
    p.add_argument("--language", default=None)
    p.add_argument("--out-dir", default=None, help="Where to write the report (default <video dir>/verify/)")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("list", help="List styles")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="Print a style's profile and render settings")
    p.add_argument("name")
    p.set_defaults(func=cmd_show)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
