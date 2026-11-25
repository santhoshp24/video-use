"""Generate a music bed with YuE2-3B on a hosted Hugging Face Space.

The bed this writes goes straight into mix_audio.py, which levels it against
the dialogue, loops or trims it to the cut, fades it and ducks it under speech:

    python helpers/gen_music.py --style "warm lo-fi hip hop, mellow keys" \
        --instrumental --out-dir edit/music --generate
    python helpers/mix_audio.py edit/cut.mp4 -o edit/final.mp4 --music edit/music/music_<id>.flac

Why a Space: YuE2-3B needs a 24 GB NVIDIA GPU on Linux to run locally. The
default Space (mrfakename/yue2-3b) runs it remotely. It is run by a third
party, not the model authors: your style and lyrics are sent to it. A request
takes a few minutes and waits in the Space's queue. Set HF_TOKEN in .env or
the environment to use your own Hugging Face GPU quota.

LICENSE: YuE2-3B weights are CC BY-NC 4.0 (non-commercial). Do not use the
output in commercial or monetized work without checking the terms.

Nothing is sent without --generate. Without it the script prints the plan and
which beds are not generated yet (exit 2), like mix_audio.py's effects.
Results are cached by every request parameter in --out-dir, so asking again
for the same bed reuses the file. Each bed gets a .json sidecar with its
settings and the ABC score the model planned.

Contrasting beds (SKILL.md: offer two and let the user listen):
    --style "driving synthwave, punchy drums" --style "sparse acoustic guitar, soft piano"
Every style is generated once per --seed.

--instrumental: the Space always takes lyrics. With this flag the lyrics are
section tags only and "instrumental, no vocals" is added to the style. The
model card does not document instrumental output, so listen for stray vocals.

Song length cannot be set: it follows the lyrics/sections. mix_audio.py loops
a short bed and trims a long one.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_SPACE = "mrfakename/yue2-3b"
API_NAME = "generate_song"
INSTRUMENTAL_LYRICS = "[Intro]\n\n[Verse]\n\n[Chorus]\n\n[Verse]\n\n[Chorus]\n\n[Outro]"
INSTRUMENTAL_STYLE = "instrumental, no vocals"
LICENSE_NOTE = "YuE2-3B weights are CC BY-NC 4.0 (non-commercial)."


def space_url(space: str) -> str:
    """'owner/name' -> 'https://owner-name.hf.space' (Hugging Face's subdomain rule)."""
    if space.startswith(("http://", "https://")):
        return space.rstrip("/")
    if space.count("/") != 1:
        raise ValueError(f"expected a Space id like owner/name, got {space!r}")
    sub = re.sub(r"[^a-z0-9-]", "-", space.replace("/", "-").lower())
    return f"https://{sub}.hf.space"


def load_hf_token() -> str | None:
    for candidate in [Path(__file__).resolve().parent.parent / ".env", Path(".env")]:
        if candidate.exists():
            for line in candidate.read_text().splitlines():
                k, _, v = line.strip().partition("=")
                if k.strip() == "HF_TOKEN" and v.strip():
                    return v.strip().strip('"').strip("'")
    return os.environ.get("HF_TOKEN") or None


def build_request(style: str, lyrics: str | None, instrumental: bool, planning: str,
                  quality: int, seed: int) -> dict:
    if instrumental:
        if INSTRUMENTAL_STYLE not in style.lower():
            style = f"{style.rstrip(' ,.')}, {INSTRUMENTAL_STYLE}"
        lyrics = lyrics or INSTRUMENTAL_LYRICS
    if not lyrics or not lyrics.strip():
        raise ValueError("lyrics are required (or use --instrumental)")
    return {"style": style, "lyrics": lyrics, "planning_mode": planning,
            "render_quality": quality, "seed": seed}


def cache_key(space: str, req: dict) -> str:
    blob = json.dumps({"space": space, **req}, sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:12]


def parse_sse(text: str) -> tuple[str, object]:
    """Last event of a Gradio /call stream -> (event, parsed data)."""
    event, data = "", None
    for line in text.splitlines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            raw = line[5:].strip()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = raw
    return event, data


def file_url(item, base: str) -> str | None:
    if isinstance(item, dict):
        if item.get("url"):
            return item["url"]
        if item.get("path"):
            return f"{base}/gradio_api/file={item['path']}"
    return None


def call_space(base: str, req: dict, token: str | None, timeout: float) -> list:
    import requests

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    payload = {"data": [req["style"], req["lyrics"], req["planning_mode"],
                        req["render_quality"], req["seed"]]}
    resp = requests.post(f"{base}/gradio_api/call/{API_NAME}", json=payload, headers=headers, timeout=60)
    if resp.status_code != 200:
        raise RuntimeError(f"Space rejected the request ({resp.status_code}): {resp.text[:300]}")
    event_id = resp.json()["event_id"]
    stream = requests.get(f"{base}/gradio_api/call/{API_NAME}/{event_id}", headers=headers,
                          timeout=timeout, stream=True)
    text = "".join(chunk for chunk in stream.iter_content(chunk_size=None, decode_unicode=True) if chunk)
    event, data = parse_sse(text)
    if event != "complete" or not isinstance(data, list):
        if "illegal duration" in str(data).lower():
            raise RuntimeError(
                "the Space asks ZeroGPU for more GPU time per song (~3 min) than your Hugging Face account "
                "allows. It needs HF_TOKEN from a Hugging Face PRO account, or point --space at your own "
                f"duplicate of the Space on paid GPU hardware. Space said: {str(data)[:200]}")
        raise RuntimeError(f"Space returned {event or 'no event'}: {str(data)[:300]} "
                           "(the queue may be full or your GPU quota used up; set HF_TOKEN or retry later)")
    return data


def download(url: str, dest: Path, token: str | None) -> None:
    import requests

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    resp = requests.get(url, headers=headers, timeout=300)
    resp.raise_for_status()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(resp.content)


def probe_duration(path: Path) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, check=True,
        )
        return float(out.stdout.strip())
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None


def generate(space: str, req: dict, dest: Path, fmt: str, token: str | None, timeout: float) -> Path:
    base = space_url(space)
    t0 = time.time()
    data = call_space(base, req, token, timeout)
    mp3, flac = (data + [None, None])[:2]
    url = file_url(flac if fmt == "flac" else mp3, base) or file_url(mp3 if fmt == "flac" else flac, base)
    if not url:
        raise RuntimeError(f"Space returned no audio file: {str(data)[:300]}")
    if not url.split("?")[0].lower().endswith("." + fmt):
        dest = dest.with_suffix(Path(url.split("?")[0]).suffix or dest.suffix)
    download(url, dest, token)
    score = data[2] if len(data) > 2 and isinstance(data[2], str) else ""
    meta = {"space": space, "request": req, "file": dest.name, "abc_score": score,
            "seconds_to_generate": round(time.time() - t0, 1), "license": LICENSE_NOTE}
    dest.with_suffix(".json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return dest


def find_cached(out_dir: Path, digest: str) -> Path | None:
    for ext in (".flac", ".mp3", ".wav"):
        p = out_dir / f"music_{digest}{ext}"
        if p.exists():
            return p
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate a music bed with YuE2-3B on a Hugging Face Space")
    ap.add_argument("--style", action="append", required=True,
                    help="Style prompt (genre, instruments, mood, tempo). Repeat for contrasting beds.")
    lyr = ap.add_mutually_exclusive_group()
    lyr.add_argument("--lyrics", type=str, default=None, help="Lyrics with [Verse]/[Chorus] tags")
    lyr.add_argument("--lyrics-file", type=Path, default=None)
    ap.add_argument("--instrumental", action="store_true",
                    help="Section tags as lyrics + 'instrumental, no vocals' in the style")
    ap.add_argument("--seed", type=int, action="append", default=None, help="Repeat for more takes (default 42)")
    ap.add_argument("--planning", choices=["full", "melody", "off"], default="full",
                    help="Symbolic planning: melody+chords, melody only, or none (default full)")
    ap.add_argument("--quality", type=int, choices=[16, 32], default=16, help="Render steps (default 16)")
    ap.add_argument("--format", choices=["flac", "mp3"], default="flac")
    ap.add_argument("--out-dir", type=Path, default=Path("music"), help="Cache folder (use <edit>/music)")
    ap.add_argument("--space", default=DEFAULT_SPACE, help=f"Space id or URL (default {DEFAULT_SPACE})")
    ap.add_argument("--timeout", type=float, default=900, help="Seconds to wait for one song (default 900)")
    ap.add_argument("--generate", action="store_true", help="Send the request(s) to the Space")
    ap.add_argument("--dry-run", action="store_true", help="Print the plan and stop")
    args = ap.parse_args()

    lyrics = args.lyrics_file.read_text(encoding="utf-8") if args.lyrics_file else args.lyrics
    seeds = args.seed or [42]
    try:
        jobs = []
        for style in args.style:
            for seed in seeds:
                req = build_request(style, lyrics, args.instrumental, args.planning, args.quality, seed)
                jobs.append((req, cache_key(args.space, req)))
    except ValueError as e:
        sys.exit(str(e))

    print(f"Space: {args.space} ({space_url(args.space)})   {LICENSE_NOTE}")
    pending = []
    for req, digest in jobs:
        cached = find_cached(args.out_dir, digest)
        state = f"cached {cached}" if cached else "not generated"
        print(f'  [{digest}] seed={req["seed"]} planning={req["planning_mode"]} quality={req["render_quality"]}: '
              f'"{req["style"]}" -> {state}')
        if not cached:
            pending.append((req, digest))

    if args.dry_run:
        return
    if pending and not args.generate:
        print(f"{len(pending)} bed(s) not generated yet. This sends the style and lyrics to the Space "
              "and takes a few minutes each, so it needs --generate.")
        sys.exit(2)

    token = load_hf_token()
    failed = 0
    for req, digest in pending:
        dest = args.out_dir / f"music_{digest}.{args.format}"
        print(f"  generating [{digest}] (a few minutes; waiting in the Space queue)...", flush=True)
        try:
            generate(args.space, req, dest, args.format, token, args.timeout)
        except Exception as e:  # noqa: BLE001 - report and continue with the other beds
            failed += 1
            print(f"  [{digest}] failed: {e}", file=sys.stderr)

    print("Beds (pass one to mix_audio.py --music):")
    for req, digest in jobs:
        p = find_cached(args.out_dir, digest)
        if p:
            dur = probe_duration(p)
            print(f"  {p}  {f'{dur:.1f}s' if dur else ''}  \"{req['style']}\" seed={req['seed']}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
