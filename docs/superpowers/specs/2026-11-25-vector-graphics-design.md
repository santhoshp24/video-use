# Vector graphics in video-use: design

Date: 2026-11-25. Branch: `add-vector-graphics` (stacked on `add-music-generation`).

## Intent

Final videos should be able to carry vector graphics from two sources:

1. **The user's own files**, mainly logos. The main use is a persistent watermark, plus end-screen logos.
2. **Graphics Claude designs for each video**: lower-thirds, name tags, callout boxes, arrows and pointers, social icons, progress bars, explainer illustrations built from layers.

Some sit still (watermark, a static lower-third). Others animate on key moments (an icon popping on a spoken word, a lower-third sliding in, an illustration whose layers move). Everything must stay sharp at any output resolution, from a phone at 1080x1920 to a 4K monitor.

## Goals

- Place a still SVG (or PNG) anywhere on the frame with a position, size, opacity and fades, from the EDL.
- A one-line watermark: the user's logo in a corner for the whole video.
- Store the user's logos once and reuse them in every edit.
- Animated vector graphics built in HyperFrames, rendered with a transparent background and placed the same way as stills.
- Clear guidance in SKILL.md on designing SVGs per video: brand palette and fonts from the conversation, layers named for animation, and where graphics should and shouldn't go.

## Non-goals (this round)

- Masks and transitions: geometric wipes, reveal shapes, masks that track a moving subject. These cut into the footage rather than sitting on top, and come in a second round.
- An SVG editor or any UI. Graphics are authored as code.
- Detailed hand-drawn illustration. Figma's vector generation or user-supplied SVGs cover that when needed.

## Anti-goals

- **Captions covered by a graphic.** Subtitles stay last in the filter chain (Hard Rule 1). A watermark or lower-third placed over the caption zone is a bug even if it renders.
- **Soft or blurry logos.** An SVG must be rasterized at the exact pixel size it occupies on screen, never rendered small and scaled up.
- **Breaking existing edits.** Overlay entries that don't use the new keys must render exactly as they do today.
- **A black box behind a "transparent" animation.** If alpha is lost, the render must fail loudly rather than ship.

## Constraints

- Windows 11, ffmpeg without librsvg (it can't read SVG), project venv on Python 3.15 with no pip. No new Python dependencies.
- Chrome is installed at `C:\Program Files\Google\Chrome\Application\chrome.exe`. Playwright's Chromium is also present under `%LOCALAPPDATA%\ms-playwright`.
- `render.py` composites overlays in one final ffmpeg pass: base, then overlays (PTS-shifted, Hard Rule 4), then subtitles last.
- HyperFrames is already the engine for web-style animation slots (`npx --yes hyperframes ...`) and can render transparent WebM.

## Approaches

| | Approach | Trade-off |
|-|-|-|
| **A (chosen)** | **Headless Chrome** turns SVG into a transparent PNG at the exact on-screen size | No new dependencies. Same rendering engine as HyperFrames, so a still and an animated version of one design look identical (fonts, filters, anti-aliasing). About 1-2 s per graphic. |
| B | resvg, a standalone SVG renderer | Faster, no browser. Needs a new binary or package (Python 3.15 wheels are uncertain), and text/filter rendering differs slightly from Chrome. |
| C | Everything through HyperFrames, stills as one-frame compositions | One engine, but a full composition render just to place a corner logo is slow and heavy. Dropped. |

The user picked A.

## Design

### 1. `helpers/svg_still.py`: SVG to transparent PNG

```
python helpers/svg_still.py logo.svg -o logo.png --width 240 [--height H]
```

- Reads the SVG's `viewBox` (or `width`/`height`) for its aspect ratio. Given one of `--width`/`--height`, computes the other. Given both, fits inside the box, keeping the aspect.
- Writes a tiny HTML page in a temp dir: transparent `html, body`, no margin, the SVG inlined (so relative `<image href>` and `@font-face` URLs resolve against the SVG's folder via `<base href>`), sized to exactly W x H CSS pixels.
- Runs Chrome: `--headless=new --disable-gpu --hide-scrollbars --default-background-color=00000000 --force-device-scale-factor=1 --window-size=W,H --screenshot=<out> <page.html>`.
- Finds Chrome in this order: `--chrome` flag, `VIDEO_USE_CHROME` env var, standard Chrome/Edge install paths on Windows/macOS/Linux, then Playwright's Chromium. Exits with a clear message if none is found.
- Checks the PNG: right size, has an alpha channel, and is not fully transparent (catches a broken SVG that rendered nothing).
- Importable: `rasterize(svg: Path, out: Path, width: int | None, height: int | None) -> Path` for `render.py` to call.

### 2. Overlay entries in `edl.json`: new optional keys

Existing entries (`file`, `start_in_output`, `duration`) keep working unchanged. New optional keys:

```json
{
  "file": "graphics/lower_third.svg",
  "start_in_output": 4.2,
  "duration": 5.0,
  "anchor": "bottom-left",
  "margin": 0.05,
  "width": 0.45,
  "opacity": 1.0,
  "fade_in": 0.25,
  "fade_out": 0.25
}
```

- `anchor`: `top-left`, `top`, `top-right`, `left`, `center`, `right`, `bottom-left`, `bottom`, `bottom-right`. Default `top-left` with margin 0, which equals today's behaviour.
- `margin`: fraction of the frame's shorter side (so 0.04 is the same visual gap on 16:9 and 9:16), or an integer in pixels.
- `x`, `y`: explicit top-left position in pixels. Overrides `anchor`/`margin`.
- `width`: fraction of frame width (0-1) or pixels (>1). `height` likewise. Neither: the file's own size (today's behaviour).
- `opacity`: 0-1, default 1.
- `fade_in`, `fade_out`: seconds, default 0. Fades are on alpha only, so the footage underneath never dims.

How `render.py` treats each file type:

- **`.svg`**: rasterized with `svg_still.rasterize` at the final on-screen pixel size, computed from the output resolution and `width`/`height`. Cached in `<edit>/graphics/cache/<name>_<hash>_<W>x<H>.png`, the hash covering the SVG's bytes, so editing the SVG re-renders it.
- **`.png`, `.jpg`, `.webp`**: input as `-loop 1 -t <duration> -i file`. Fades happen inside the window, not after it.
- **`.webm`**: input with `-c:v libvpx-vp9` before `-i`, so the alpha channel survives (ffmpeg's native VP9 decoder drops it).
- **`.mov`** (ProRes 4444) and **`.mp4`**: as today. If the overlay claims a transparent background but the file has no alpha, that's for the self-check below.

Filter per overlay, in order: `setpts` shift (unchanged, Hard Rule 4), `format=rgba`, `scale` (only if a size was given and the file isn't an already-sized SVG render), `colorchannelmixer=aa=<opacity>` (if not 1), `fade=t=in:st=<t>:d=<fade_in>:alpha=1` and `fade=t=out:st=<end-fade_out>:d=<fade_out>:alpha=1`, then `overlay=x=<X>:y=<Y>:enable='between(t,...)'`. X and Y come from anchor and margin as ffmpeg expressions on `main_w`, `main_h`, `overlay_w`, `overlay_h`, so they are correct after scaling. Subtitles stay last.

### 3. Watermark: top-level `watermark` key

```json
"watermark": {"file": "brand:logo", "anchor": "top-right", "width": 0.10, "opacity": 0.8,
              "margin": 0.04, "from": 0, "to": null}
```

- Expands into one overlay running from `from` (default 0) to `to` (default: the end of the output). Placed **under** every other overlay, so a lower-third or animation is never hidden behind the logo.
- `to` lets the logo stop before an end card that shows a big logo of its own.
- **Only when the user asks for it** (user's decision). `brand.json`'s watermark settings are the defaults used when they do ask; they never add a watermark on their own. Claude doesn't suggest one on every edit either.

### 4. Brand library: the user's logos, stored once

- Folder: `~/video-use-brand/` (override with `VIDEO_USE_BRAND`), matching how the styles library lives in `~/video-use-styles/`.
- Contents: logo files (`logo.svg`, `logo-white.svg`, `logo-mark.svg`, ...) and a `brand.json` with palette, fonts and the default watermark settings.
- Brand fonts go in `~/video-use-brand/fonts/`. `svg_still` adds an `@font-face` rule for every font file there, so graphics use the real brand font even if it isn't installed on the system (otherwise Chrome silently falls back to a default font). HyperFrames slots copy the same files. *(Builder-check call: Claude's.)*
- In EDL `file` fields, `brand:<name>` resolves to `~/video-use-brand/<name>.svg` (or `.png`).
- SKILL.md: on the first edit that uses a logo, ask the user for their logo files and palette, copy them into the brand library, and write `brand.json`. Later edits reuse it without asking again. A dark-footage/light-footage logo pair is common, so ask whether they have both.

### 5. Graphics Claude designs per video

- Still graphics: Claude writes SVGs into `<edit>/graphics/` (for example `lower_third_anna.svg`, `arrow_settings.svg`) and references them in `overlays`.
- Animated graphics: one HyperFrames slot per moment, in `<edit>/animations/slot_<id>/`, as today. The SVG is inlined in the composition, with each animatable part in its own `<g id="...">`, rendered with `--format webm` for transparency, and placed using the same overlay keys. Several slots are built by parallel sub-agents (Hard Rule 10).
- One design can be both: the SVG in `graphics/` is the source of truth, and the HyperFrames slot inlines that same file. A still and an animated version then match exactly.
- SKILL.md gets a "Vector graphics" section: palette and fonts come from the conversation or `brand.json`, never assumed. Keep graphics out of the caption zone (bottom ~20% when subtitles are on) and the platform UI zones on 9:16 (right edge buttons, bottom caption bar). Time animated payoffs to the spoken word the same way animations are synced today. Keep text in graphics short enough to read at 1x.

### 6. Self-check (added to SKILL.md's self-eval)

- For every overlay window, pull a frame with `timeline_view.py` and look at it: graphic present, sharp, in the intended place, not covering captions.
- `render.py` fails (rather than warns) if a `.webm` or `.mov` overlay meant to be transparent decodes without alpha, or if an SVG renders fully transparent.

### 7. Tests

- Unit tests for the filter builder: anchor/margin maths for 16:9 and 9:16, `x`/`y` override, fraction vs pixel sizes, opacity and fade filters, input flags per file type (`-loop 1`, `-c:v libvpx-vp9`), the watermark expanding to the right window and order, and an old-style overlay producing exactly today's filter string.
- `svg_still` tests: aspect maths from `viewBox`; a real render of a small SVG checked for size, alpha and non-empty pixels. Skipped if no Chrome is found.
- One end-to-end render: a 3-second generated colour clip with a watermark SVG and a faded PNG overlay, then pixel checks on frames inside and outside the windows.

## Left to the builder

- Exact Chrome flags if `--screenshot` misbehaves with transparency on this Chrome version. Playwright's Chromium is the fallback path.
- How `render.py` learns the output resolution before compositing (probe the base clip).
- Cache cleanup policy for `<edit>/graphics/cache/` (none needed now).
- Wording and placement of the new SKILL.md sections, keeping its existing tone.
