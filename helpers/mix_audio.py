"""Mix a music bed and sound effects into a rendered cut, then master once.

Run render.py with --no-loudnorm first, so the only loudness pass is the one
this script does on the finished mix (SKILL.md: "master once").

What it does:
  1. Decodes the cut's dialogue, finds where speech is (energy gate with a hold).
  2. Music bed: levelled RELATIVE to the dialogue, looped if short, faded in/out,
     and ducked under speech by --duck-db (default 13 dB) with lookahead.
  3. Sound effects: each one placed so its transient lands on the visible frame
     (start = t - attack). Levelled relative to the dialogue's speech peaks.
  4. Writes the mix as float PCM, measures it, applies two-pass loudnorm
     (-14 LUFS / -1 dBTP / LRA 11, same targets as render.py), muxes with the
     cut's video stream copied untouched.

Effects can come from files, or be generated with ElevenLabs Sound Effects from
a text prompt. Generation spends credits, so it only runs with --generate;
results are cached by prompt+duration in <sfx-dir>.

Usage:
    python helpers/mix_audio.py edit/cut.mp4 -o edit/final.mp4 --music bed.mp3
    python helpers/mix_audio.py cut.mp4 -o final.mp4 \
        --sfx "3.2=whoosh.wav" --sfx "10.5=hit.wav,gain=-3,attack=peak"
    python helpers/mix_audio.py cut.mp4 -o final.mp4 --sfx-list sfx.json --generate
    python helpers/mix_audio.py cut.mp4 -o final.mp4 --music bed.mp3 --dry-run

--sfx "TIME=FILE[,gain=DB][,attack=auto|peak|SECONDS]"
    TIME  : output-timeline second of the visible contact frame
    gain  : dB relative to the dialogue's speech peak (default -6)
    attack: seconds into the file where the hit lands. auto = first sample within
            30 dB of the file's peak (SKILL.md rule); peak = loudest sample; or
            give seconds. 0 = the file starts on the hit.

--sfx-list FILE.json: a list of
    {"t": 3.2, "file": "whoosh.wav", "gain_db": -8, "attack": "auto"}
    {"t": 10.5, "prompt": "short soft UI click", "duration": 0.6, "gain_db": -10}
Entries with "prompt" and no "file" are generated (needs --generate).

Memory note: the mix is held in RAM as float32 stereo (~23 MB per minute).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf

from render import LOUDNORM_I, LOUDNORM_LRA, LOUDNORM_TP, measure_loudness
from transcribe import load_api_key

SR = 48000
HOP = SR // 100  # 10 ms analysis blocks
SFX_URL = "https://api.elevenlabs.io/v1/sound-generation"


# -------- ffmpeg io ----------------------------------------------------------


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(out.stdout.strip())


def has_audio(path: Path) -> bool:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    return bool(out.stdout.strip())


def decode(path: Path, start: float = 0.0) -> np.ndarray:
    """Any audio/video file -> float32 stereo at 48 kHz, shape (n, 2)."""
    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path), "-vn", "-map", "0:a:0",
            "-f", "f32le", "-ac", "2", "-ar", str(SR), "-"]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"could not decode {path}: {proc.stderr.decode(errors='replace')[-300:]}")
    return np.frombuffer(proc.stdout, dtype="<f4").reshape(-1, 2).copy()


def rms_db(x: np.ndarray) -> float:
    if x.size == 0:
        return float("-inf")
    return float(20 * np.log10(np.sqrt(np.mean(np.square(x, dtype=np.float64))) + 1e-12))


def fit(x: np.ndarray, n: int) -> np.ndarray:
    """Pad with silence or trim so len(x) == n."""
    if len(x) >= n:
        return x[:n]
    return np.concatenate([x, np.zeros((n - len(x), 2), np.float32)])


# -------- speech detection and ducking ---------------------------------------


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """(start, end) index pairs of consecutive True values, end exclusive."""
    padded = np.concatenate(([False], mask, [False]))
    edges = np.flatnonzero(padded[1:] != padded[:-1])
    return list(zip(edges[::2], edges[1::2]))


def speech_activity(dlg: np.ndarray, thresh_db: float, hold_s: float,
                    min_s: float = 0.05) -> np.ndarray:
    """One bool per 10 ms block: is somebody talking.

    Energy gate; drops blips shorter than min_s (a click is not speech) and
    bridges gaps up to hold_s (a breath between words must not un-duck the bed).
    """
    mono = dlg.mean(axis=1)
    n = int(np.ceil(len(mono) / HOP))
    padded = np.zeros(n * HOP, np.float32)
    padded[: len(mono)] = mono
    rms = np.sqrt(np.square(padded.reshape(n, HOP), dtype=np.float64).mean(axis=1) + 1e-12)
    mask = 20 * np.log10(rms) > thresh_db
    for s, e in _runs(mask):
        if e - s < max(1, int(min_s * 100)):
            mask[s:e] = False
    runs = _runs(mask)
    for (_, e0), (s1, _) in zip(runs, runs[1:]):
        if s1 - e0 <= int(hold_s * 100):
            mask[e0:s1] = True
    return mask


def speech_levels(dlg: np.ndarray, mask: np.ndarray) -> tuple[float, float] | None:
    """(RMS dBFS, peak dBFS) of the dialogue while speech is active."""
    mono = dlg.mean(axis=1)
    sel = mono[np.repeat(mask, HOP)[: len(mono)]]
    if sel.size == 0:
        return None
    return rms_db(sel), float(20 * np.log10(np.percentile(np.abs(sel), 99.9) + 1e-12))


def duck_curve(mask: np.ndarray, n_samples: int, duck_db: float, lookahead_s: float,
               attack_s: float, release_s: float) -> tuple[np.ndarray, np.ndarray]:
    """Per-sample linear gain for the music, plus the 10 ms dB curve (for reporting)."""
    target = np.where(mask, -float(duck_db), 0.0)
    la = int(round(lookahead_s * 100))
    if la > 0 and len(target):
        target = np.concatenate([target[la:], np.full(min(la, len(target)), target[-1])])
    a_att = 1 - np.exp(-1 / max(attack_s * 100, 1e-3))
    a_rel = 1 - np.exp(-1 / max(release_s * 100, 1e-3))
    curve = np.empty_like(target)
    cur = 0.0
    for i, t in enumerate(target):
        cur += (a_att if t < cur else a_rel) * (t - cur)
        curve[i] = cur
    pos = np.arange(n_samples) / HOP - 0.5
    db = np.interp(pos, np.arange(len(curve)), curve)
    return (10 ** (db / 20)).astype(np.float32), curve


# -------- music --------------------------------------------------------------


def fade_env(n: int, fade_in: int, fade_out: int) -> np.ndarray:
    env = np.ones(n, np.float32)
    fade_in, fade_out = min(fade_in, n), min(fade_out, n)
    if fade_in > 0:
        env[:fade_in] *= (0.5 - 0.5 * np.cos(np.pi * np.arange(fade_in) / fade_in)).astype(np.float32)
    if fade_out > 0:
        env[n - fade_out:] *= (0.5 + 0.5 * np.cos(np.pi * np.arange(fade_out) / fade_out)).astype(np.float32)
    return env


def build_music(args, n_total: int, speech_rms: float) -> tuple[np.ndarray, float]:
    """The music bed at full timeline length, levelled and faded, NOT yet ducked."""
    music = decode(args.music, start=args.music_from)
    if len(music) == 0:
        sys.exit(f"music file has no audio: {args.music}")
    end_s = args.music_end if args.music_end is not None else n_total / SR
    need = min(n_total, int(round(end_s * SR)))
    if len(music) < need:
        if args.no_loop:
            print(f"  note: music is {len(music) / SR:.1f}s, shorter than the {need / SR:.1f}s it must cover; "
                  "the rest stays silent (drop --no-loop to loop it)")
        else:
            print(f"  note: music is {len(music) / SR:.1f}s; looping it to cover {need / SR:.1f}s "
                  "(a loop point is audible on some tracks - prefer a longer bed)")
            music = np.tile(music, (int(np.ceil(need / len(music))), 1))
    music = music[:need]
    if args.music_db is not None:
        gain_db = args.music_db
    else:
        gain_db = (speech_rms + args.music_rel) - rms_db(music)
    music = music * (10 ** (gain_db / 20))
    env = fade_env(len(music), int(args.music_fade_in * SR), int(args.music_fade_out * SR))
    music = music * env[:, None]
    return fit(music, n_total), gain_db


# -------- sound effects ------------------------------------------------------


def parse_attack(value) -> str | float:
    if isinstance(value, (int, float)):
        return float(value)
    v = str(value).strip().lower()
    return v if v in ("auto", "peak") else float(v)


def parse_sfx_arg(text: str) -> dict:
    if "=" not in text:
        sys.exit(f'bad --sfx "{text}": expected TIME=FILE[,gain=DB][,attack=auto|peak|SECONDS]')
    t, rest = text.split("=", 1)
    parts = [p.strip() for p in rest.split(",")]
    spec = {"t": float(t), "file": parts[0], "gain_db": -6.0, "attack": "auto"}
    for kv in parts[1:]:
        k, _, v = kv.partition("=")
        if k == "gain":
            spec["gain_db"] = float(v)
        elif k == "attack":
            spec["attack"] = parse_attack(v)
        else:
            sys.exit(f'bad --sfx option "{kv}" (use gain= or attack=)')
    return spec


def measure_attack(mono_abs: np.ndarray, mode) -> float:
    """Seconds into the file where the hit lands."""
    if isinstance(mode, float):
        return mode
    peak = float(mono_abs.max())
    if peak <= 0:
        return 0.0
    if mode == "peak":
        return float(np.argmax(mono_abs)) / SR
    return float(np.argmax(mono_abs >= peak * 10 ** (-30 / 20))) / SR


def generate_sfx(prompt: str, duration: float | None, dest: Path) -> None:
    import requests

    body: dict = {"text": prompt, "prompt_influence": 0.3}
    if duration:
        body["duration_seconds"] = max(0.5, min(30.0, float(duration)))
    resp = requests.post(SFX_URL, headers={"xi-api-key": load_api_key()}, json=body, timeout=180)
    if resp.status_code != 200:
        raise RuntimeError(f"ElevenLabs sound-generation returned {resp.status_code}: {resp.text[:300]}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(resp.content)


def resolve_sfx(specs: list[dict], sfx_dir: Path, generate: bool, search: list[Path]) -> list[dict]:
    pending: list[tuple[dict, Path]] = []
    for s in specs:
        s.setdefault("gain_db", -6.0)
        s["attack"] = parse_attack(s.get("attack", "auto"))
        if s.get("file"):
            p = Path(s["file"]).expanduser()
            cands = [p] if p.is_absolute() else [d / p for d in search]
            found = next((c for c in cands if c.exists()), None)
            if found is None:
                sys.exit(f"sound effect file not found: {s['file']} (looked in {', '.join(str(d) for d in search)})")
            s["path"] = found
        elif s.get("prompt"):
            digest = hashlib.sha1(f"{s['prompt']}|{s.get('duration')}".encode()).hexdigest()[:12]
            s["path"] = sfx_dir / f"gen_{digest}.mp3"
            if not s["path"].exists():
                pending.append((s, s["path"]))
        else:
            sys.exit(f"sfx entry at t={s.get('t')} needs either file or prompt")
    if pending:
        if not generate:
            print(f"{len(pending)} effect(s) are not generated yet. Generating spends ElevenLabs credits, so it "
                  "needs --generate:")
            for s, _ in pending:
                print(f'  t={s["t"]}: "{s["prompt"]}" ({s.get("duration", "auto")}s)')
            sys.exit(2)
        for s, dest in pending:
            print(f'  generating: "{s["prompt"]}" -> {dest.name}')
            generate_sfx(s["prompt"], s.get("duration"), dest)
    return specs


def place_sfx(specs: list[dict], n_total: int, speech_peak: float) -> np.ndarray:
    out = np.zeros((n_total, 2), np.float32)
    for s in sorted(specs, key=lambda x: x["t"]):
        clip = decode(s["path"])
        mono_abs = np.abs(clip).max(axis=1) if len(clip) else np.zeros(1)
        peak = float(mono_abs.max())
        if peak <= 0:
            print(f"  skipped (silent file): {s['path'].name}")
            continue
        attack = measure_attack(mono_abs, s["attack"])
        clip = clip / peak * 10 ** ((speech_peak + s["gain_db"]) / 20)
        start = int(round((s["t"] - attack) * SR))
        s["_attack"], s["_start"] = attack, start / SR
        if start < 0:
            print(f"  note: {s['path'].name} at t={s['t']} would start before 0:00; trimming its first {-start / SR:.2f}s")
            clip, start = clip[-start:], 0
        end = min(n_total, start + len(clip))
        piece = clip[: end - start].copy()
        ramp = min(len(piece), int(0.02 * SR))
        if end - start < len(clip) and ramp:  # cut off by the end of the video: no click
            piece[-ramp:] *= np.linspace(1, 0, ramp, dtype=np.float32)[:, None]
        out[start:end] += piece
    return out


# -------- master and mux -----------------------------------------------------


def loudnorm_filter(m: dict) -> str:
    return (f"loudnorm=I={LOUDNORM_I}:TP={LOUDNORM_TP}:LRA={LOUDNORM_LRA}"
            f":measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}"
            f":measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true")


def parse_sections(text: str) -> list[tuple[str, float, float]]:
    out = []
    for part in text.split(","):
        name, _, rng = part.partition("=")
        a, _, b = rng.partition("-")
        out.append((name.strip(), float(a), float(b)))
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Mix music + sound effects into a rendered cut and master once")
    ap.add_argument("video", type=Path, help="Rendered cut (use render.py --no-loudnorm)")
    ap.add_argument("-o", "--output", type=Path, required=True)
    ap.add_argument("--music", type=Path, default=None, help="Music bed (any audio file)")
    ap.add_argument("--music-rel", type=float, default=-10.0,
                    help="Music level vs the dialogue's speech RMS before ducking, dB (default -10)")
    ap.add_argument("--music-db", type=float, default=None, help="Absolute music gain in dB; overrides --music-rel")
    ap.add_argument("--music-from", type=float, default=0.0, help="Start this many seconds into the music file")
    ap.add_argument("--music-end", type=float, default=None,
                    help="Output second where the music ends (fade-out finishes here); default end of video")
    ap.add_argument("--music-fade-in", type=float, default=1.0)
    ap.add_argument("--music-fade-out", type=float, default=1.5)
    ap.add_argument("--no-loop", action="store_true", help="Do not loop a music file that is too short")
    ap.add_argument("--no-duck", action="store_true")
    ap.add_argument("--duck-db", type=float, default=13.0, help="Duck depth under speech, dB (default 13)")
    ap.add_argument("--duck-lookahead", type=float, default=0.10)
    ap.add_argument("--duck-attack", type=float, default=0.08)
    ap.add_argument("--duck-release", type=float, default=0.45)
    ap.add_argument("--duck-hold", type=float, default=0.35, help="Bridge speech gaps up to this many seconds")
    ap.add_argument("--speech-threshold", type=float, default=-40.0,
                    help="Dialogue blocks above this dBFS RMS count as speech (default -40)")
    ap.add_argument("--sfx", action="append", default=[], metavar="TIME=FILE[,gain=DB][,attack=...]")
    ap.add_argument("--sfx-list", type=Path, default=None, help="JSON list of effects")
    ap.add_argument("--sfx-dir", type=Path, default=None, help="Cache for generated effects (default <video dir>/sfx)")
    ap.add_argument("--generate", action="store_true", help="Allow ElevenLabs SFX generation (spends credits)")
    ap.add_argument("--no-loudnorm", action="store_true")
    ap.add_argument("--stems-dir", type=Path, default=None, help="Also write dialogue/music/sfx stems here")
    ap.add_argument("--sections", type=str, default=None,
                    help='Report RMS per section of the result, e.g. "dialogue=0-12,end card=12-15"')
    ap.add_argument("--dry-run", action="store_true", help="Print the plan and stop")
    args = ap.parse_args()

    video = args.video.resolve()
    if not video.exists():
        sys.exit(f"video not found: {video}")
    if args.music and not args.music.exists():
        sys.exit(f"music not found: {args.music}")
    out_path = args.output.resolve()

    specs = [parse_sfx_arg(s) for s in args.sfx]
    if args.sfx_list:
        specs += json.loads(args.sfx_list.read_text())
    if not args.music and not specs:
        sys.exit("nothing to mix: give --music and/or --sfx/--sfx-list")

    sfx_dir = (args.sfx_dir or (video.parent / "sfx")).resolve()
    specs = resolve_sfx(specs, sfx_dir, args.generate, [Path.cwd(), video.parent, sfx_dir])

    dur = probe_duration(video)
    n_total = int(round(dur * SR))
    dlg = fit(decode(video), n_total) if has_audio(video) else np.zeros((n_total, 2), np.float32)
    mask = speech_activity(dlg, args.speech_threshold, args.duck_hold)
    levels = speech_levels(dlg, mask)
    if levels is None:
        speech_rms, speech_peak = -20.0, -3.0
        print("no speech found in the cut; levelling against -20 dBFS RMS / -3 dBFS peak")
    else:
        speech_rms, speech_peak = levels
    print(f"{video.name}: {dur:.2f}s, speech {mask.mean() * 100:.0f}% of the time, "
          f"speech RMS {speech_rms:.1f} dBFS, peak {speech_peak:.1f} dBFS")

    music_stem = np.zeros((n_total, 2), np.float32)
    if args.music:
        raw, gain_db = build_music(args, n_total, speech_rms)
        if args.no_duck:
            music_stem = raw
            print(f"music: {args.music.name}, gain {gain_db:+.1f} dB, no ducking")
        else:
            gain, curve = duck_curve(mask, n_total, args.duck_db, args.duck_lookahead,
                                     args.duck_attack, args.duck_release)
            music_stem = raw * gain[:, None]
            print(f"music: {args.music.name}, gain {gain_db:+.1f} dB, ducked up to {-curve.min():.1f} dB under speech")

    sfx_stem = np.zeros((n_total, 2), np.float32)
    if specs:
        sfx_stem = place_sfx(specs, n_total, speech_peak)
        print(f"{len(specs)} sound effect(s):")
        for s in sorted(specs, key=lambda x: x["t"]):
            print(f"  t={s['t']:7.2f}s  {s['path'].name:<28} attack {s.get('_attack', 0):.3f}s "
                  f"-> file starts at {s.get('_start', s['t']):.3f}s  ({s['gain_db']:+.0f} dB vs speech peak)")

    if args.dry_run:
        print("dry run: nothing written")
        return

    mix = dlg + music_stem + sfx_stem
    peak = float(np.abs(mix).max())
    if peak > 0.99:
        print(f"mix peaks at {20 * np.log10(peak):+.1f} dBFS; scaling down before mastering")
        mix = mix * (0.99 / peak)

    if args.stems_dir:
        args.stems_dir.mkdir(parents=True, exist_ok=True)
        for name, stem in (("dialogue", dlg), ("music", music_stem), ("sfx", sfx_stem)):
            sf.write(str(args.stems_dir / f"{name}.wav"), stem, SR, subtype="FLOAT")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        premix = Path(tmp) / "premix.wav"
        sf.write(str(premix), mix, SR, subtype="FLOAT")
        af: list[str] = []
        if not args.no_loudnorm:
            print("loudnorm pass 1: measuring the mix")
            m = measure_loudness(premix)
            if m is None:
                sys.exit("loudness measurement failed")
            print(f"  measured: I={m['input_i']} LUFS  TP={m['input_tp']}  LRA={m['input_lra']}")
            af = ["-af", loudnorm_filter(m)]
        cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats", "-i", str(video), "-i", str(premix),
               "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", *af,
               "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", str(out_path)]
        print(f"muxing -> {out_path.name}")
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    final = measure_loudness(out_path)
    if final:
        print(f"result: I={final['input_i']} LUFS  TP={final['input_tp']} dBTP  LRA={final['input_lra']} LU "
              f"(targets {LOUDNORM_I} / {LOUDNORM_TP})")
    if args.sections:
        audio = decode(out_path)
        print("RMS per section of the result:")
        for name, a, b in parse_sections(args.sections):
            print(f"  {name:<14} {a:6.1f}-{b:6.1f}s  {rms_db(audio[int(a * SR):int(b * SR)]):6.1f} dBFS")
    print(f"done: {out_path} ({out_path.stat().st_size / 1048576:.1f} MB)")


if __name__ == "__main__":
    main()
