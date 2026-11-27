---
name: video-use
description: Edit any video by conversation. Transcribe, cut, color grade, generate overlay animations, burn subtitles — for talking heads, montages, tutorials, travel, interviews. No presets, no menus. Ask questions, confirm the plan, execute, iterate, persist. Production-correctness rules are hard; everything else is artistic freedom.
---

# Video Use

## Principle

1. **LLM reasons from raw transcript + on-demand visuals.** The only derived artifact that earns its keep is a packed phrase-level transcript (`takes_packed.md`). Everything else — filler tagging, retake detection, shot classification, emphasis scoring — you derive at decision time.
2. **Audio is primary, visuals follow.** Cut candidates come from speech boundaries and silence gaps. Drill into visuals only at decision points.
3. **Ask → confirm → execute → iterate → persist.** Never touch the cut until the user has confirmed the strategy in plain English.
4. **Generalize.** Do not assume what kind of video this is. Look at the material, ask the user, then edit.
5. **Artistic freedom is the default.** Every specific value, preset, font, color, duration, pitch structure, and technique in this document is a *worked example* from one proven video — not a mandate. Read them to understand what's possible and why each worked. Then make your own taste calls based on what the material actually is and what the user actually wants. **The only things you MUST do are in the Hard Rules section below.** Everything else is yours.
6. **Invent freely.** If the material calls for a technique not described here — split-screen, picture-in-picture, lower-third identity cards, reaction cuts, speed ramps, freeze frames, crossfades, match cuts, L-cuts, J-cuts, speed ramps over breath, whatever — build it. The helpers are ffmpeg and PIL. They can do anything the format supports. Do not wait for permission.
7. **Verify your own output before showing it to the user.** If you wouldn't ship it, don't present it.

## Hard Rules (production correctness — non-negotiable)

These are the things where deviation produces silent failures or broken output. They are not taste, they are correctness. Memorize them.

1. **Subtitles are applied LAST in the filter chain**, after every overlay. Otherwise overlays hide captions. Silent failure.
2. **Per-segment extract → lossless `-c copy` concat**, not single-pass filtergraph. Otherwise you double-encode every segment when overlays are added.
3. **30ms audio fades at every segment boundary** (`afade=t=in:st=0:d=0.03,afade=t=out:st={dur-0.03}:d=0.03`). Otherwise audible pops at every cut.
4. **Overlays use `setpts=PTS-STARTPTS+T/TB`** to shift the overlay's frame 0 to its window start. Otherwise you see the middle of the animation during the overlay window.
5. **Master SRT uses output-timeline offsets**: `output_time = word.start - segment_start + segment_offset`. Otherwise captions misalign after segment concat.
6. **Never cut inside a word.** Snap every cut edge to a word boundary from the Scribe transcript.
7. **Pad every cut edge.** Working window: 30–200ms. Scribe timestamps drift 50–100ms — padding absorbs the drift. Tighter for fast-paced, looser for cinematic.
8. **Word-level verbatim ASR only.** Never SRT/phrase mode (loses sub-second gap data). Never normalized fillers (loses editorial signal).
9. **Cache transcripts per source.** Never re-transcribe unless the source file itself changed.
10. **Parallel sub-agents for multiple animations.** Never sequential. Spawn N at once via the `Agent` tool; total wall time ≈ slowest one.
11. **Strategy confirmation before execution.** Never touch the cut until the user has approved the plain-English plan.
12. **All session outputs in `<videos_dir>/edit/`.** Never write inside the `video-use/` project directory.

Everything else in this document is a worked example. Deviate whenever the material calls for it.

## Directory layout

The skill lives in `video-use/`. User footage lives wherever they put it. All session outputs go into `<videos_dir>/edit/`.

```
<videos_dir>/
├── <source files, untouched>
└── edit/
    ├── project.md               ← memory; appended every session
    ├── takes_packed.md          ← phrase-level transcripts, the LLM's primary reading view
    ├── edl.json                 ← cut decisions
    ├── transcripts/<name>.json  ← cached raw Scribe JSON
    ├── animations/slot_<id>/    ← per-animation source + render + reasoning
    ├── clips_graded/            ← per-segment extracts with grade + fades
    ├── master.srt               ← output-timeline subtitles
    ├── downloads/               ← yt-dlp outputs
    ├── sfx/                     ← generated sound effects, cached by prompt
    ├── verify/                  ← debug frames / timeline PNGs
    ├── preview.mp4
    └── final.mp4
```

## Setup

First-time install lives in `install.md` (clone, deps, ffmpeg, skill registration, API key). Don't re-run it every session; on cold start just verify:

- `ELEVENLABS_API_KEY` resolves — either in the environment or in `.env` at the video-use repo root. If missing, ask the user to paste one and write it to `.env` (never to the user's `<videos_dir>`).
- `ffmpeg` + `ffprobe` on PATH.
- Python deps installed (`uv sync` or `pip install -e .` inside the repo).
- Node.js + npm available if the session needs HyperFrames or Remotion slots. HyperFrames currently requires Node.js 22+.
- `yt-dlp`, HyperFrames, Remotion, Manim installed only on first use.
- First-use animation setup happens inside the slot directory, never at the video-use repo root. HyperFrames can be invoked with `npx --yes hyperframes ...`; Remotion can be scaffolded with `npx create-video@latest` or installed as a project-local dependency before using its `remotion render` command.
- This skill vendors `skills/manim-video/`. Read its SKILL.md when building a Manim slot.

Helpers (`helpers/transcribe.py`, `helpers/render.py`, etc.) live alongside this SKILL.md. Resolve their paths relative to the directory containing this file — the skill is typically symlinked at `~/.claude/skills/video-use/` or `~/.codex/skills/video-use/`.

## Helpers

- **`transcribe.py <video>`** — single-file Scribe call. `--num-speakers N` optional. Cached.
- **`transcribe_batch.py <videos_dir>`** — 4-worker parallel transcription. Use for multi-take.
- **`pack_transcripts.py --edit-dir <dir>`** — `transcripts/*.json` → `takes_packed.md` (phrase-level, break on silence ≥ 0.5s).
- **`timeline_view.py <video> <start> <end>`** — filmstrip + waveform PNG. On-demand visual drill-down. **Not a scan tool** — use it at decision points, not constantly.
- **`render.py <edl.json> -o <out>`** — per-segment extract → concat → overlays (PTS-shifted) → subtitles LAST. `--preview` for 720p fast. `--build-subtitles` to generate master.srt inline.
- **`grade.py <in> -o <out>`** — ffmpeg filter chain grade. Presets + `--filter '<raw>'` for custom. `--lut file.cube [--lut-strength 0.7]` adds a LUT on top; `--list-luts` shows the library.
- **`mix_audio.py <cut.mp4> -o <out>`** — music bed + sound effects onto a finished cut: music levelled against the dialogue and ducked under speech, effects placed so the hit lands on the visible frame, then ONE two-pass loudnorm. Needs a cut from `render.py --no-loudnorm`. `--dry-run` prints the plan. Effects can be generated with ElevenLabs only with `--generate` (spends credits).
- **`gen_music.py --style "<prompt>" --instrumental --out-dir <edit>/music`** — generates a music bed with YuE2-3B on a hosted Hugging Face Space, for `mix_audio.py --music`. Sends nothing without `--generate`. Repeat `--style` for contrasting beds. Output is non-commercial (CC BY-NC 4.0).
- **`svg_still.py <in.svg> -o <out.png> --width N`** — SVG to transparent PNG with headless Chrome, at an exact pixel size. `render.py` calls it for `.svg` overlays automatically; run it by hand to look at a graphic before rendering.
- **`overlays.py init-brand <logo.svg>... [--palette "#hex,#hex"] [--font file.ttf]`** — stores the user's logos, palette and fonts once in the brand library (`~/video-use-brand/`, or `VIDEO_USE_BRAND`). The first logo is the default watermark.

For animations, create `<edit>/animations/slot_<id>/` with `Bash` and spawn a sub-agent via the `Agent` tool.

## The process

1. **Inventory.** `ffprobe` every source. `transcribe_batch.py` on the directory. `pack_transcripts.py` to produce `takes_packed.md`. Sample one or two `timeline_view`s for a visual first impression.
2. **Pre-scan for problems.** One pass over `takes_packed.md` to note verbal slips, obvious mis-speaks, or phrasings to avoid. Plain list, feed into the editor brief.
3. **Converse.** Describe what you see in plain English. Ask questions *shaped by the material*. Collect: content type, target length/aspect, aesthetic/brand direction, pacing feel, must-preserve moments, must-cut moments, animation and grade preferences, subtitle needs. Do not use a fixed checklist — the right questions are different every time.
4. **Propose strategy.** 4–8 sentences: shape, take choices, cut direction, animation plan, grade direction, subtitle style, length estimate. **Wait for confirmation.**
5. **Execute.** Produce `edl.json` via the editor sub-agent brief. Drill into `timeline_view` at ambiguous moments. Build animations in parallel sub-agents. Apply grade per-segment. Compose via `render.py`.
6. **Preview.** `render.py --preview` (add `--no-loudnorm` if `mix_audio.py` will follow, so loudness is mastered once on the final mix).
7. **Self-eval (before showing the user).** Run `timeline_view` on the **rendered output** (not the sources) at every cut boundary (±1.5s window). Check each image for:
   - Visual discontinuity / flash / jump at the cut
   - Waveform spike at the boundary (audio pop that slipped past the 30ms fade)
   - Subtitle hidden behind an overlay (Rule 1 violation)
   - Overlay misaligned or showing wrong frames (Rule 4 violation)
   - Graphics: for every overlay window and the watermark, `Read` a frame from inside it. The graphic is present, sharp, where you placed it, inside the frame and not covering captions. `render.py` prints a warning for any graphic in the caption zone: look at that frame.

   Also sample: first 2s, last 2s, and 2–3 mid-points — check grade consistency, subtitle readability, overall coherence. Run `ffprobe` on the output to verify duration matches the EDL expectation.

   Measure the audio, don't assume it: `ffmpeg -i out.mp4 -af ebur128=peak=true -f null -` for integrated loudness and true peak, plus RMS per section (dialogue, music-only, end card). An end card 15 dB under the dialogue, or effects louder than speech, is a bug. You cannot listen: say so, and report the numbers.

   For anything the user will publish (launch, promo, ad), also spawn one **critic sub-agent** with the rendered file, the EDL, and any reference videos the user gave. Brief it to roast, not to praise: a verdict, ranked problems with timecodes and evidence (frames, levels), and the 5 fixes to do first. Fresh eyes catch what the author stopped seeing — cut-off payoff lines, 0.5s memes, unreadable 28px text at phone size.

   If anything fails: fix → re-render → re-eval. **Cap at 3 self-eval passes** — if issues remain after 3, flag them to the user rather than looping forever. Only present the preview once the self-eval passes.
8. **Iterate + persist.** Natural-language feedback, re-plan, re-render. Never re-transcribe. Final render on confirmation. Append to `project.md`.

## Cut craft (techniques)

- **Audio-first.** Candidate cuts from word boundaries and silence gaps.
- **Preserve peaks.** Laughs, punchlines, emphasis beats. Extend past punchlines to include reactions — the laugh IS the beat.
- **Speaker handoffs** benefit from air between utterances. Common values: 400–600ms. Less for fast-paced, more for cinematic. Taste call.
- **Audio events as signals.** `(laughs)`, `(sighs)`, `(applause)` mark beats. Extend past them.
- **Silence gaps are cut candidates.** Silences ≥400ms are usually the cleanest. 150–400ms phrase boundaries are usable with a visual check. <150ms is unsafe (mid-phrase).
- **Example cut padding** (the launch video shipped with this): 50ms before the first kept word, 80ms after the last. Tighter for montage energy, looser for documentary. Stay in the 30–200ms working window (Hard Rule 7).
- **Never reason audio and video independently.** Every cut must work on both tracks.

## The packed transcript (primary reading view)

`pack_transcripts.py` reads all `transcripts/*.json` and produces one markdown file where each take is a list of phrase-level lines, each prefixed with its `[start-end]` time range. Phrases break on any silence ≥ 0.5s OR speaker change. This is the artifact the editor sub-agent reads to pick cuts — it gives word-boundary precision from text alone at 1/10 the tokens of raw JSON.

Example line:
```
## C0103  (duration: 43.0s, 8 phrases)
  [002.52-005.36] S0 Ninety percent of what a web agent does is completely wasted.
  [006.08-006.74] S0 We fixed this.
```

## Editor sub-agent brief (for multi-take selection)

When the task is "pick the best take of each beat across many clips," spawn a dedicated sub-agent with a brief shaped like this. The structure is load-bearing; the pitch-shape example is not.

```
You are editing a <type> video. Pick the best take of each beat and 
assemble them chronologically by beat, not by source clip order.

INPUTS:
  - takes_packed.md (time-annotated phrase-level transcripts of all takes)
  - Product/narrative context: <2 sentences from the user>
  - Speaker(s): <name, role, delivery style note>
  - Expected structure: <pick an archetype or invent one>
  - Verbal slips to avoid: <list from the pre-scan pass>
  - Target runtime: <seconds>

Common structural archetypes (pick, adapt, or invent):
  - Tech launch / demo:   HOOK → PROBLEM → SOLUTION → BENEFIT → EXAMPLE → CTA
  - Tutorial:             INTRO → SETUP → STEPS → GOTCHAS → RECAP
  - Interview:            (QUESTION → ANSWER → FOLLOWUP) repeat
  - Travel / event:       ARRIVAL → HIGHLIGHTS → QUIET MOMENTS → DEPARTURE
  - Documentary:          THESIS → EVIDENCE → COUNTERPOINT → CONCLUSION
  - Music / performance:  INTRO → VERSE → CHORUS → BRIDGE → OUTRO
  - Or invent your own.

RULES:
  - Start/end times must fall on word boundaries from the transcript.
  - Pad cut boundaries (working window 30–200ms).
  - Prefer silences ≥ 400ms as cut targets.
  - Unavoidable slips are kept if no better take exists. Note them in "reason".
  - If over budget, revise: drop a beat or trim tails. Report total and self-correct.

OUTPUT (JSON array, no prose):
  [{"source": "C0103", "start": 2.42, "end": 6.85, "beat": "HOOK",
    "quote": "...", "reason": "..."}, ...]

Return the final EDL and a one-line total runtime check.
```

## Color grade (when requested)

Your job is to **reason about the image**, not apply a preset. Look at a frame (via `timeline_view`), decide what's wrong, adjust one thing, look again.

Mental model is ASC CDL. Per channel: `out = (in * slope + offset) ** power`, then global saturation. `slope` → highlights, `offset` → shadows, `power` → midtones.

**Example filter chains** (`grade.py` has `--list-presets`; use them as starting points or mix your own):

- **`warm_cinematic`** — retro/technical, subtle teal/orange split, desaturated. Shipped in a real launch video. Safe for talking heads.
- **`neutral_punch`** — minimal corrective: contrast bump + gentle S-curve. No hue shifts.
- **`none`** — straight copy. Default when the user hasn't asked.

For anything else — portraiture, nature, product, music video, documentary — invent your own chain. `grade.py --filter '<raw ffmpeg>'` accepts any filter string.

Hard rules: apply **per-segment during extraction** (not post-concat, which re-encodes twice). Never go aggressive without testing skin tones.

**LUTs.** `render.py` applies a `.cube` / `.3dl` LUT per segment, after the `grade` field. In the EDL: `"lut": "look.cube"` (or `{"file": "look.cube", "strength": 0.7}`) for everything, `"lut_by_source": {"A001": "slog3_to_709.cube", "*": "look.cube"}` when cameras differ, or `"lut"` on one range (`false` switches it off there). Bare names are looked up in `$VIDEO_USE_LUT_DIR`, then `~/.video-use/luts/`. A LUT assumes a specific input: a camera-log LUT on Rec.709 footage (or the reverse) looks wrong, so check the source's colour space first and `timeline_view` a frame before and after. Below 100% strength is often right for skin. HLG/PQ sources are tone-mapped to SDR before the grade, so use Rec.709 LUTs on them.

## Subtitles (when requested)

Subtitles have three dimensions worth reasoning about: **chunking** (1/2/3/sentence per line), **case** (UPPER/Title/Natural), and **placement** (margin from bottom). The right combo depends on content.

**Worked styles** — pick, adapt, or invent:

**`bold-overlay`** — short-form tech launch, fast-paced social. ~2-word chunks, UPPERCASE, break on punctuation and pauses ≥ 0.3s, grow to 3 words rather than flash a cue < 0.35s (`chunk_words` in `render.py`), Helvetica 18 Bold, white-on-outline, `MarginV=35`. `render.py` ships with this as `SUB_FORCE_STYLE`.

```
FontName=Helvetica,FontSize=18,Bold=1,
PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BackColour=&H00000000,
BorderStyle=1,Outline=2,Shadow=0,
Alignment=2,MarginV=35
```

**`natural-sentence`** (if you invent this mode) — narrative, documentary, education. 4–7 word chunks, sentence case, break on natural pauses, `MarginV=60–80`, larger font for readability, slightly wider max-width. No shipped force_style — design one if you need it.

Invent a third style if neither fits. Hard rules: subtitles LAST (Rule 1), output-timeline offsets (Rule 5).

## Animations (when requested)

Animations match the content and the brand. **Get the palette, font, and visual language from the conversation** — never assume a default. If the user hasn't told you, propose a palette in the strategy phase and wait for confirmation before building anything.

**Tool options:**

Pick the engine per animation slot. Do not default to Remotion just because the animation is web-adjacent.

- **HyperFrames** — Browser-native HTML/CSS/GSAP video compositions: product UI motion, website-to-video or mockup-to-video captures, kinetic typography, landing-page/storyboard promos, data-driven UI states, transparent WebM overlays, and clips that need deterministic frame capture plus HyperFrames lint/validate/render checks. Best when the animation should be authored and verified like a web composition instead of a React component tree.
- **Remotion** — React/CSS compositions with component state, reusable React primitives, or an existing Remotion brand system. Best when the user specifically asks for React/Remotion or when React composition is the simpler authoring model.
- **Manim** — formal diagrams, state machines, equation derivations, graph morphs. Read `skills/manim-video/SKILL.md` and its references for depth.
- **PIL + PNG sequence + ffmpeg** — simple overlay cards: counters, typewriter text, single bar reveals, progressive draws. Fast to iterate, any aesthetic you want. The launch video used this.

For HyperFrames slots, scaffold the slot inside `edit/animations/slot_<id>/` with `npx --yes hyperframes init . --example blank --non-interactive --skip-skills`, build the HTML composition there, run the HyperFrames checks that fit the slot (`lint`, `validate`, and a draft render when practical), then produce the final overlay video with `npx --yes hyperframes render . -o render.mp4` or `--format webm -o render.webm` when alpha is required. Point the EDL overlay `file` at the actual rendered path. A `.webm`/`.mov` overlay without an alpha channel fails the render (it would show as an opaque box); set `"opaque": true` only for a clip that is meant to cover what's under it.

For Remotion slots, keep the Remotion project isolated inside the same slot directory, scaffold with `npx create-video@latest` or install Remotion locally there, render the composition to `render.mp4` with the project-local `remotion render` command, and verify duration and dimensions with `ffprobe`.

None is mandatory. Invent hybrids if useful (e.g., PIL background with a HyperFrames or Remotion layer on top).

**Duration rules of thumb, context-dependent:**

- **Sync-to-narration explanations.** A viewer needs to parse the content at 1×. Rough floor 3s, typical 5–7s for simple cards, 8–14s for complex diagrams. The launch video shipped at 5–7s per simple card.
- **Beat-synced accents** (music video, fast montage). 0.5–2s is fine — they're visual accents, not information. The "readable at 1×" rule becomes *"recognizable at 1×"*, not *"fully parseable."*
- **Hold the final frame ≥ 1s** before the cut (universal).
- **Over voiceover:** total duration ≥ `narration_length + 1s` (universal).
- **Never parallel-reveal independent elements** — the eye can't track two new things at once. One thing, pause, next thing.

**Animation payoff timing (rule for sync-to-narration):** get the payoff word's timestamp. Start the overlay `reveal_duration` seconds earlier so the landing frame coincides with the spoken payoff word. Without this sync the animation feels disconnected.

**Easing** (universal — never `linear`, it looks robotic):

```python
def ease_out_cubic(t):    return 1 - (1 - t) ** 3
def ease_in_out_cubic(t):
    if t < 0.5: return 4 * t ** 3
    return 1 - (-2 * t + 2) ** 3 / 2
```

`ease_out_cubic` for single reveals (slow landing). `ease_in_out_cubic` for continuous draws.

**Typing text anchor trick:** center on the FULL string's width, not the partial-string width — otherwise text slides left during reveal.

**Example palette** (the launch video — one aesthetic among infinite):
- Background `(10, 10, 10)` near-black
- Accent `#FF5A00` / `(255, 90, 0)` orange
- Labels `(110, 110, 110)` dim gray
- Font: Menlo Bold at `/System/Library/Fonts/Menlo.ttc` (index 1)
- ≤ 2 accent colors, ~40% empty space, minimal chrome
- Result: terminal / retro tech feel

This is one style. If the brand is warm and serif, use that. If it's colorful and playful, use that. If the user handed you a style guide, follow it. If they didn't, propose one and confirm.

**Fonts fail silently.** A web font that didn't load renders in a fallback face with no error — the video ships in "almost Arial". In HyperFrames/Remotion, await the font load and then assert it: `if (!document.fonts.check('700 76px "Inter"')) throw new Error(...)`. In PIL, pass an explicit font path; never rely on the default.

**Worked example — "show the edit" hook** (a launch video for this tool). Instead of a title card, the first 3s visualize the editing itself: each transcript word pops in on its Scribe timestamp, with bars under it drawn from the real audio envelope; a filler ("ummm") grows letter by letter while it is spoken, turns orange and is cut out on screen at the same frame the audio cuts, and the next line lands immediately. It works because the picture is *driven by the same data as the sound* — one composition (Remotion) reads frame-exact word/envelope JSON produced in Python, so nothing can drift. Use the idea whenever the story is "we removed something": make the removal visible.

**Parallel sub-agent brief** — each animation is one sub-agent spawned via the `Agent` tool. Each prompt is self-contained (sub-agents have no parent context). Include:

1. One-sentence goal: *"Build ONE animation: [spec]. Nothing else."*
2. Absolute output path (`<edit>/animations/slot_<id>/render.mp4`)
3. Exact technical spec: resolution, fps, codec, pix_fmt, CRF, duration
4. Style palette as concrete values (RGB tuples, hex, or reference to a design system)
5. Font path with index
6. Frame-by-frame timeline (what happens when, with easing)
7. Anti-list ("no chrome, no extras, no titles unless specified")
8. Code pattern reference (copy helpers inline, don't import across slots)
9. Deliverable checklist (script, render, verify duration via ffprobe, report)
10. **"Do not ask questions. If anything is ambiguous, pick the most obvious interpretation and proceed."**

One sub-agent = one file (unique filenames, parallel agents don't overwrite each other).

## Vector graphics (when requested)

Logos from the user's files, plus graphics you design for this video: lower-thirds, name tags, callout boxes, arrows and pointers, social icons, progress bars, explainer illustrations. You write them as SVG; still ones go straight into `overlays`, animated ones go through a HyperFrames slot. Both stay sharp at any output size because an SVG is rasterized at the exact pixels it covers.

- **Watermark only when the user asks.** Never add one by default, and don't suggest it on every edit. When asked, use the `watermark` key; `brand.json` holds the defaults.
- **Brand library first time.** The first time a logo is needed, ask for the logo files (and whether there's a version for dark and one for light footage), the palette, and font files. Run `overlays.py init-brand`. Later edits reuse it without asking again; refer to logos as `brand:<name>`.
- **Palette and fonts come from the conversation or `brand.json`.** Never assume a default. Fonts in `~/video-use-brand/fonts/` are loaded for every graphic: use a name from `brand.json` → `font_families` in the SVG's `font-family`, and `font-weight` to pick bold.
- **Per-video graphics live in `<edit>/graphics/`** as SVG, one file per graphic (`lower_third_anna.svg`, `arrow_settings.svg`). Use a `viewBox` sized to the graphic, not the whole frame; position it with `anchor`/`margin` in the EDL.
- **Animated: the same SVG, in a HyperFrames slot.** Inline the file from `graphics/` in the composition so still and animated versions match, copy `~/video-use-brand/fonts/` into the slot and load them with `@font-face` (family names are in `brand.json` → `font_families`) and check a draft frame shows the real font, put each part that moves in its own `<g id="...">`, render `--format webm -o render.webm`, and place it with the same overlay keys. Several slots: parallel sub-agents (Hard Rule 10). Sync the payoff to the spoken word like any animation.
- **Keep clear of captions and platform UI.** With subtitles on, keep graphics out of the bottom ~20% (`render.py` warns). On 9:16, also keep off the right edge (like/comment buttons) and the bottom bar.
- **Readable at 1×.** A lower-third is a name and a short role, not a sentence. Text in a graphic is on screen for seconds, not minutes.
- **What you draw well:** flat and geometric design — shapes, icons, arrows, charts, layouts. For detailed illustration (characters, painterly art), offer Figma vector generation or ask the user for an SVG.

## Music and sound effects (when requested)

Sound is where generated videos sound cheap. Worked rules from launch edits:

- **Fewer effects.** Every effect is tied to something visible (a cut, a landing, a click). ~20 stock whooshes/risers/impacts in 18s reads as generic; ~8 reads as designed.
- **Hit on the frame.** Most effects have an attack (silence or a build before the transient). Measure it (first sample above ~-30 dBFS of the peak) and start the file `attack` seconds *before* the visible contact frame.
- **Duck music under speech** (roughly -12 to -15 dB relative to its music-only level), and ramp it out before a stinger or end card instead of letting its own tail decay under your CTA.
- **Master once:** mix to PCM, then two-pass loudnorm (-14 LUFS, true peak ≤ -1 dBTP) on the final mix. Then measure per section (see Self-eval).
- **Music taste is the user's call.** Generated music defaults to "hype"; offer two contrasting beds and let the user listen. Don't claim a mix sounds good — you can only measure it.

**Tooling: `mix_audio.py`** does the ducking, placement and mastering above. Render the cut with `render.py --no-loudnorm`, then `mix_audio.py cut.mp4 -o final.mp4 --music bed.mp3 --sfx "3.2=whoosh.wav" --sections "dialogue=0-12,end card=12-15"`. It levels the bed relative to speech (`--music-rel`, default -10 dB), ducks 13 dB under speech with lookahead, aligns each effect's attack to the visible frame (`attack=auto|peak|seconds`), masters once, and prints loudness plus RMS per section: report those numbers, since you cannot listen. Run `--dry-run` first and show the user the plan. For effects from text, put `{"t": ..., "prompt": ..., "duration": ...}` entries in `--sfx-list`; generation needs `--generate` and an ElevenLabs key, and results are cached in `<edit>/sfx/`. 

**Generated music: `gen_music.py`** (YuE2-3B, run on the `mrfakename/yue2-3b` Hugging Face Space because it needs a 24 GB NVIDIA GPU locally). Before generating, tell the user three things and get their go-ahead: the weights are **CC BY-NC 4.0, so the bed is for non-commercial work only** (for client or monetized videos, ask for a licensed bed instead); the style and lyrics go to a Space run by a third party; and each bed takes a few minutes in a shared queue. Then:
`gen_music.py --style "driving synthwave, punchy drums, 110 bpm" --style "sparse acoustic guitar, soft piano" --instrumental --out-dir <edit>/music --generate`.
Two contrasting styles give the user a real choice; extra `--seed`s only give takes of the same style. `--instrumental` sends section tags as lyrics and adds "instrumental, no vocals" to the style. The model card doesn't document instrumental output, so warn the user to listen for stray vocals. Song length follows the sections and can't be set; `mix_audio.py` loops or trims the bed. Results are cached in `<edit>/music/` with a `.json` sidecar (settings and the planned ABC score). **The Space asks for ~3 min of ZeroGPU time per song, which is over the anonymous/free limit**: it needs `HF_TOKEN` in `.env` from a Hugging Face PRO account, or `--space <url>` pointing at the user's own duplicate of the Space on paid GPU hardware. If neither is set up, say so and ask for a licensed bed.

## Output spec

Match the source unless the user asked for something specific. Common targets: `1920×1080@24` cinematic, `1920×1080@30` screen content, `1080×1920@30` vertical social, `3840×2160@24` 4K cinema, `1080×1080@30` square. `render.py` defaults the scale to 1080p from any source; pass `--filter` or edit the extract command for other targets. Worth asking the user which delivery format matters.

## EDL format

```json
{
  "version": 1,
  "sources": {"C0103": "/abs/path/C0103.MP4", "C0108": "/abs/path/C0108.MP4"},
  "ranges": [
    {"source": "C0103", "start": 2.42, "end": 6.85,
     "beat": "HOOK", "quote": "...", "reason": "Cleanest delivery, stops before slip at 38.46."},
    {"source": "C0108", "start": 14.30, "end": 28.90,
     "beat": "SOLUTION", "quote": "...", "reason": "Only take without the false start."}
  ],
  "grade": "warm_cinematic",
  "overlays": [
    {"file": "edit/animations/slot_1/render.mp4", "start_in_output": 0.0, "duration": 5.0},
    {"file": "graphics/lower_third_anna.svg", "start_in_output": 4.2, "duration": 5.0,
     "anchor": "bottom-left", "margin": 0.05, "width": 0.45, "fade_in": 0.25, "fade_out": 0.25},
    {"file": "edit/animations/slot_2/render.webm", "start_in_output": 12.0, "duration": 2.5,
     "anchor": "right", "margin": 0.04, "width": 0.3}
  ],
  "watermark": {"file": "brand:logo", "anchor": "top-right", "width": 0.10, "opacity": 0.8},
  "subtitles": "edit/master.srt",
  "total_duration_s": 87.4
}
```

`grade` is a preset name or raw ffmpeg filter. `overlays` are rendered animation clips or graphics (`.svg`, `.png`, `.webm`/`.mov` with alpha, `.mp4`); `file` may be `brand:<name>` for the brand library. Optional overlay keys: `anchor` (`top-left` default, `top`, `top-right`, `left`, `center`, `right`, `bottom-left`, `bottom`, `bottom-right`), `margin` (≤1 = fraction of the frame's shorter side, else px), `x`/`y` (px, override anchor), `width`/`height` (≤1 = fraction of the frame, else px), `opacity` (0–1), `fade_in`/`fade_out` (seconds, alpha only), `opaque: true` (skip the alpha check for a deliberately opaque `.webm`/`.mov`). An entry without them renders as a full-size overlay at the top-left, as before. `watermark` is optional, only when the user asked for one: missing keys come from `brand.json`; `from`/`to` (seconds) limit it, e.g. to stop before an end card; it sits under every other overlay. `subtitles` is optional and applied LAST. `lut`, `lut_by_source` and a per-range `lut` are optional (see Color grade → LUTs).

## Styles — learn from reference videos (when the user has references)

A *style* is the user's taste, learned from 3–5 videos they love and kept across projects: a measured profile plus rules you write, refined by every correction. It lives in a library outside any project (`$VIDEO_USE_STYLES`, default `~/video-use-styles/<name>/`), so one style serves every future edit.

**Helper: `style.py`**

- **`style.py learn <name> <url-or-file>...`** — downloads each reference with yt-dlp (cached), measures it, writes `references/<id>/analysis.json`, `shots.jpg` (one labelled frame per shot) and `hook.jpg` (first 3s), then aggregates into `measurements.json` and creates `profile.md` + `render.json` (or refreshes only the measured block of an existing profile — your rules are kept). Run it again with more links to extend a style. `--cookies-from-browser chrome` when Instagram/TikTok wants a sign-in; or have the user save the reel and pass the file. `--no-transcribe` skips Scribe (no speech numbers).
- **`style.py check <name> <rendered.mp4>`** — measures an edit and prints a target-vs-actual table (LOW / HIGH / ok). `--transcript` or `--transcribe` to include speech numbers.
- **`style.py list`**, **`style.py show <name>`**.
- **`render.py --style <name>`** (or `"style": "<name>"` in the EDL) — applies the style's `render.json` captions: `chunk_words`, `chunk_max_words`, `chunk_min_s`, `chunk_pause_s`, `case` (`upper|natural|lower|title`), `force_style` (libass). Unset keys keep render.py's defaults.

**What is measured vs what you must look at.** Measured: shot lengths and cuts/min, cut types (punch-in with scale, punch-out, jump, new shot), words/s, gaps between kept words (how hard pauses were cut), fillers, time to first word, hook and last line, loudness, music-bed level under speech, audio accents on cuts. Not measured: caption font/colour/position/words-on-screen, text overlays, B-roll, transitions, grade. Read those from `shots.jpg` and `hook.jpg` (`Read` the images; zoom in with `timeline_view.py` on the reference when a detail is unclear). Cut types and accents are heuristics — confirm them on the frames before writing a rule.

**Creating a style** (when the user gives reference links or says "edit like these"):

1. Ask for a name (e.g. `plotcurve-explainer`, `talking-head-tips`). One style per kind of video: do not blend a calm explainer and a hype reel into one profile.
2. `style.py learn <name> <links...>`.
3. Look at every `shots.jpg` and `hook.jpg`. Then fill `profile.md`: each rule concrete and numbered where a number exists ("median shot 2.4s, never hold a talking shot past 4s", "punch in ~1.25x on the payoff line of each beat", "captions 3 words, white bold with black outline, lower third, key word yellow", "whoosh only on punch-ins", "end on the hook, no goodbye"). Where references disagree, write the range and say which way you lean.
4. Mirror the caption look in `render.json` (`force_style` in libass terms, plus chunking and case).
5. Show the user the rules in plain English and get a yes before using the style. They may want to keep or drop things.

**Using a style.** At step 3 of the process, ask which style applies (`style.py list`) — or the user names it. `Read` its `profile.md` and treat the rules as the default answers to your strategy questions; still ask about what the material needs that the style doesn't cover. Name the style in the strategy you propose, set `"style"` in the EDL, and note it in `project.md`. The profile is the starting taste, not a cage: principle 5 still holds when the material calls for something else — say so in the strategy.

**Self-eval addition.** After a style edit, run `style.py check <name> <preview>` and fix any LOW/HIGH that is not deliberate (a 20s piece will differ on length; cuts/min should not). Report the table with the preview.

**Corrections update the style.** When the user corrects an edit, ask once whether it is a rule for the style or only for this video. If it is a rule: edit the matching rule in `profile.md` (change it, don't append a contradiction), mirror caption changes in `render.json`, and add a line under *Corrections from the user* and the *Changelog* with the date. Never edit the measured block by hand — re-run `learn` to change it.

**References are for study only.** Never put a reference's footage, music or voice into an edit, and keep downloads inside the styles library. Their creators own them.

## Generated clips (when the edit needs footage nobody shot)

Video generation runs through the **fal MCP** when it is connected (tools `search_models`, `recommend_model`, `get_model_schema`, `get_pricing`, `submit_job`, `check_job`, `get_job_result`, `upload_file`). It hosts open models (Wan, LTX, HunyuanVideo) and commercial ones (Kling, Veo, Seedance) behind one account. If the tools are missing, say so and continue without generated footage. Do not improvise another provider.

**When it earns a slot:** B-roll over a long explanation, an establishing or mood shot, an abstract visual behind a title, a hook visual, or a transition plate. **Not:** anything that passes as real footage of a real person, place, event or measurement, in particular a chart or data that the real data does not show. Generated clips illustrate, they never evidence. Instagram, YouTube and TikTok ask creators to label realistic AI-generated footage, so mention it to the user when a clip is photoreal.

**Workflow:**

1. **Plan the slot in the strategy.** Give its position in the output, its duration, what it shows, its role (overlay over narration, or its own EDL range), and the aspect to request: the edit's aspect, so nothing is cropped.
2. **Pick the model with the user.** Use `recommend_model`/`search_models`, then `get_pricing`. State the price per clip and the total for all planned slots, and **wait for a yes before any paid run**. Each run costs money. For drafts, start on a cheap, fast model (LTX class). Move to a stronger one (Kling, Veo, Wan large) only for the takes that survive.
3. **Prompt like a shot list.** Write the subject, action, camera move, lens/shot size, light, palette and duration, in the style's palette if one is set. For continuity with real footage, use image-to-video from a frame of the edit (`timeline_view.py`, or an ffmpeg frame grab, then `upload_file`).
4. **Run long jobs async.** Use `submit_job`, then `check_job`, then `get_job_result`. Never resubmit to see progress, because that bills a new job.
5. **Conform at once.** Result URLs expire. Run `conform.py <url> --edit-dir <edit> --like <a source take> --name <slot> --meta '{"model":…,"prompt":…,"request_id":…,"cost_usd":…}'`. It downloads the clip and keeps the original. It writes `edit/generated/<slot>.mp4` at the edit's size and fps, with a silent 48 kHz track when the clip has none, plus `<slot>.json`. `--fit crop|pad|blur` handles an aspect mismatch, and `--trim a:b` keeps part of the clip. **Never put a raw generated file in the EDL.** A silent source makes a segment with no audio and breaks the concat. A different size breaks concat and overlays.
6. **Use it.** As an **overlay**, the narration keeps playing: add an `overlays` entry with `file: generated/<slot>.mp4`, `start_in_output` and `duration`. As a **range**, it replaces picture and sound: add it to `sources`, cut it like any take, and plan the music or voiceover under it.
7. **Log it.** In `project.md`, record each generated slot with its model, prompt, cost and the sidecar path. Report the session's total generation spend with the preview.

Look at every generated clip before using it (`timeline_view.py` on the conformed file). Check for warped hands and faces, garbled text, flicker and wrong physics. Re-generate or drop the clip. Never ship a clip you have not looked at.

## Memory — `project.md`

Append one section per session at `<edit>/project.md`:

```markdown
## Session N — YYYY-MM-DD

**Strategy:** one paragraph describing the approach
**Decisions:** take choices, cuts, grades, animations + why
**Reasoning log:** one-line rationale for non-obvious decisions
**Outstanding:** deferred items
```

On startup, read `project.md` if it exists and summarize the last session in one sentence before asking whether to continue.

## Anti-patterns

Things that consistently fail regardless of style:

- **Hierarchical pre-computed codec formats** with USABILITY / tone tags / shot layers. Over-engineering. Derive from the transcript at decision time.
- **Hand-tuned moment-scoring functions.** The LLM picks better than any heuristic you'll write.
- **Whisper SRT / phrase-level output.** Loses sub-second gap data. Always word-level verbatim.
- **Running Whisper locally on CPU.** Slow and it normalizes fillers. Use hosted Scribe.
- **Burning subtitles into base before compositing overlays.** Overlays hide them. (Hard Rule 1.)
- **Single-pass filtergraph when you have overlays.** Double re-encodes. Use per-segment extract → concat.
- **Linear animation easing.** Looks robotic. Always cubic.
- **Unverified web fonts.** A failed load silently falls back to a system face. Assert the font loaded before rendering.
- **Stock SFX on every transition.** Tie each effect to a visible event; cap the count.
- **Hard audio cuts at segment boundaries.** Audible pops. (Hard Rule 3.)
- **Typing text centered on the partial string.** Text slides left as it grows.
- **Sequential sub-agents for multiple animations.** Always parallel.
- **Editing before confirming the strategy.** Never.
- **Re-transcribing cached sources.** Immutable outputs of immutable inputs.
- **Assuming what kind of video it is.** Look first, ask second, edit last.
