# Vector Graphics Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let `render.py` place still SVG/PNG graphics and transparent animated clips anywhere on the frame (position, size, opacity, fades), add an on-request logo watermark, and keep the user's logos in a reusable brand library.

**Architecture:** A new `helpers/svg_still.py` turns SVG into a transparent PNG with headless Chrome. A new `helpers/overlays.py` turns EDL overlay entries (plus an optional watermark) into ffmpeg input args and filter chains: pure functions, unit-tested without ffmpeg. `render.py`'s `build_final_composite` delegates to it and keeps subtitles last.

**Tech Stack:** Python 3.10+ stdlib, Pillow (already a dependency), fontTools (already installed with matplotlib), ffmpeg/ffprobe, Chrome or Chromium headless. Tests use `unittest`, run with `.venv/Scripts/python.exe -m unittest discover -s tests`.

**Spec:** `docs/superpowers/specs/2026-11-25-vector-graphics-design.md`

## Global Constraints

- No new Python dependencies. Not cairosvg, resvg or Playwright for Python.
- Old overlay entries (only `file`, `start_in_output`, `duration`) must produce exactly today's filter strings: `[{i}:v]setpts=PTS-STARTPTS+{t}/TB[a{i}]` and `{prev}[a{i}]overlay=enable='between(t,{t:.3f},{end:.3f})'{next}`.
- Subtitles stay last in the filter chain (Hard Rule 1). Overlays keep the `setpts` shift (Hard Rule 4).
- SVGs are rasterized at the exact on-screen pixel size. Never rasterize small and scale up.
- Brand library: `~/video-use-brand/`, overridden by `VIDEO_USE_BRAND`. `brand:<name>` resolves to `<brand>/<name>.svg`, else `<name>.png`. Fonts in `<brand>/fonts/`.
- Graphics cache: `<edit>/graphics/cache/<stem>_<sha1(svg bytes)[:10]>_<W>x<H>.png`.
- Chrome lookup order: `--chrome` arg, then `VIDEO_USE_CHROME`, then standard Chrome/Edge paths, then Playwright Chromium under `%LOCALAPPDATA%\ms-playwright` / `~/.cache/ms-playwright`.
- Fractions: `width`, `height` and `margin` values `<= 1` are fractions (of frame width, frame height, and the frame's shorter side respectively). Values `> 1` are pixels.
- The watermark is added only when the EDL has a `watermark` key. Never by default.

## Review Focus

1. **An SVG with no `viewBox` and no numeric `width`/`height`** (e.g. `width="100%"`) has no aspect ratio. Expect a clear error naming the file, not a 0-px or square render. (Task 1 test.)
2. **Paths with spaces** in the brand folder, edit folder or font file names (common on Windows, e.g. `C:\Users\Admin\My Brand\`). Expect them to work in the Chrome page's `<base href>`, `@font-face` URLs and ffmpeg inputs. (Task 1 and Task 4 tests.)
3. **A window running past the end of the video**, such as a watermark `to` beyond the output duration or an overlay whose `start + duration` exceeds it. Expect it clamped to the end, with fade-out ending at the real end. (Task 2 test.)
4. **A graphic placed in the caption zone while subtitles are on.** Expect a printed warning naming the overlay. The render isn't blocked, because an end card can deliberately sit there. (Task 2 test.)
5. **A `.webm` overlay with no alpha channel** (an opaque render, or HyperFrames rendered without `--format webm`). Expect the render to fail with a message telling you to re-render with transparency, not a black box shipped. (Task 3 test.)

---

### Task 1: `svg_still.py`: SVG to transparent PNG

**Files:**
- Create: `helpers/svg_still.py`
- Test: `tests/test_svg_still.py`

**Interfaces:**
- Produces:
  - `svg_intrinsic_size(svg: Path) -> tuple[float, float]`: from `viewBox` (w, h), else numeric `width`/`height` attributes (strip `px`). Raises `ValueError(f"{svg}: no viewBox or numeric width/height")` otherwise.
  - `target_size(svg: Path, width: int | None, height: int | None) -> tuple[int, int]`: one given, the other from the aspect (rounded). Both given, fit inside the box keeping the aspect. Neither, the intrinsic size rounded.
  - `find_chrome(explicit: str | None = None) -> Path`: lookup order from Global Constraints. Raises `FileNotFoundError` listing the places it looked.
  - `brand_dir() -> Path`: `Path(os.environ["VIDEO_USE_BRAND"])` if set, else `Path.home() / "video-use-brand"`.
  - `font_faces(font_dir: Path) -> str`: an `@font-face` rule per `.ttf/.otf/.woff/.woff2` file. The family name comes from fontTools name ID 1, falling back to the file stem. `src: url("<file URI>")` from `Path.as_uri()` (handles spaces). Returns `""` if the folder is missing.
  - `rasterize(svg: Path, out: Path, width: int | None = None, height: int | None = None, chrome: str | None = None) -> Path`: writes the PNG and returns `out`.
  - CLI: `svg_still.py SVG -o OUT [--width N] [--height N] [--chrome PATH]`.

- [ ] **Step 1: Write the failing tests** in `tests/test_svg_still.py` (load the module the way `tests/test_gen_music.py` does):
  - `test_size_from_viewbox`: `viewBox="0 0 400 100"`, then `svg_intrinsic_size == (400.0, 100.0)` and `target_size(svg, 240, None) == (240, 60)`.
  - `test_size_from_width_height_attrs`: `width="300px" height="150"`, no viewBox, then `(300.0, 150.0)`.
  - `test_fit_inside_box`: viewBox 400x100, `target_size(svg, 200, 200) == (200, 50)`.
  - `test_no_size_raises`: `width="100%"`, no viewBox, then `ValueError` whose message contains the file name. *(Review Focus 1)*
  - `test_font_faces_uri_with_spaces`: a temp dir named `"My Brand"/fonts` holding a copy of any `.ttf` from `C:\Windows\Fonts` (skip if none). The output contains `@font-face` and `%20`.
  - `test_find_chrome_explicit_missing`: `find_chrome("C:/nope/chrome.exe")` raises `FileNotFoundError`.
  - `test_rasterize_real` (skip if `find_chrome()` raises): an SVG `viewBox="0 0 200 100"` with one red `<rect x="50" y="25" width="100" height="50"/>`, saved in a temp folder whose name contains a space *(Review Focus 2)*. Then `rasterize(svg, out, width=400)` gives a PNG with `size == (400, 200)`, mode `RGBA`, pixel `(0, 0)` alpha `== 0`, pixel `(200, 100)` approximately `(255, 0, 0, 255)` (each channel within 8).
  - `test_rasterize_empty_svg_fails` (skip without Chrome): an SVG with a viewBox and no content raises `RuntimeError` containing `"fully transparent"`.

- [ ] **Step 2: Run them to see them fail.** Run: `.venv/Scripts/python.exe -m unittest tests.test_svg_still -v`. Expected: errors, because the module doesn't exist.

- [ ] **Step 3: Implement `helpers/svg_still.py`.** The HTML page: `<!doctype html><html><head><base href="{svg.parent.as_uri()}/"><style>{font_faces(brand_dir()/"fonts")} html,body{margin:0;background:transparent;overflow:hidden} svg{display:block;width:{W}px;height:{H}px}</style></head><body>{svg text with any XML prolog/doctype stripped}</body></html>`, written to a temp dir. Chrome args: `--headless=new --disable-gpu --hide-scrollbars --force-device-scale-factor=1 --default-background-color=00000000 --window-size={W},{H} --screenshot={out} {page.as_uri()}`, with `timeout=60`. After it runs, open with PIL: if the size isn't `(W, H)`, crop to `(0, 0, W, H)` (some Chrome builds pad the screenshot) and save. Raise `RuntimeError(f"{svg}: rendered fully transparent")` if the alpha band's max is 0, and `RuntimeError` with Chrome's stderr if `out` is missing. If transparency doesn't survive on this Chrome version, try `--headless=old`, then the Playwright Chromium binary, and record which one worked in a comment.

- [ ] **Step 4: Run the tests.** Expected: all pass (the real-render tests may be skipped only on a machine without Chrome; this machine has it).

- [ ] **Step 5: Commit.** `git add helpers/svg_still.py tests/test_svg_still.py && git commit -m "Add svg_still.py: SVG to transparent PNG with headless Chrome"`

---

### Task 2: `overlays.py`: overlay entries to ffmpeg inputs and filters

**Files:**
- Create: `helpers/overlays.py`
- Test: `tests/test_overlays.py`

**Interfaces:**
- Consumes: `svg_still.target_size`, `svg_still.rasterize`, `svg_still.brand_dir` (Task 1).
- Produces:
  - `resolve_file(spec: str, edit_dir: Path) -> Path`: `brand:<name>` per Global Constraints (raises `FileNotFoundError` naming both tried paths), else absolute, or relative to `edit_dir`.
  - `expand_watermark(wm: dict | bool, output_duration: float) -> dict`: merges `brand.json["watermark"]` defaults (if `<brand>/brand.json` exists) with `wm` (`True` means defaults only). Built-in fallbacks: `file="brand:logo"`, `anchor="top-right"`, `width=0.10`, `opacity=0.8`, `margin=0.04`, `from=0`, `to=None`. Returns an overlay dict with `start_in_output=from`, `duration=(to or output_duration) - from`.
  - `@dataclass OverlayPlan: inputs: list[str]; filters: list[str]; out_label: str; warnings: list[str]`
  - `plan_overlays(overlays: list[dict], frame_w: int, frame_h: int, output_duration: float, edit_dir: Path, watermark: dict | bool | None = None, subtitles: bool = False, base_label: str = "[0:v]") -> OverlayPlan`. Input indexes start at 1 (0 is the base). The watermark, if given, goes first in the chain, so it's drawn under everything else. `inputs` is the flat list of ffmpeg args for all overlay inputs. `out_label` is the label after the last overlay (or `base_label` if there are none).
  - `classify(path: Path) -> str`: returns `"svg"`, `"image"` (`.png .jpg .jpeg .webp`) or `"video"`.

- [ ] **Step 1: Write the failing tests** in `tests/test_overlays.py`. Patch `overlays.svg_still.rasterize` to write a dummy PNG and return the path, so no Chrome is needed:
  - `test_old_entry_unchanged`: `[{"file": "a.mp4", "start_in_output": 2, "duration": 3}]` at 1920x1080 gives `filters == ["[1:v]setpts=PTS-STARTPTS+2.0/TB[a1]", "[0:v][a1]overlay=enable='between(t,2.000,5.000)'[v1]"]` and `inputs == ["-i", <abs path>]`. (Build the expected `t` with `f"{float(t)}"`, matching today's `render.py`.)
  - `test_anchor_math`: for `top-right, margin=0.04` at 1920x1080, the overlay filter contains `x=main_w-overlay_w-43:y=43` (`round(0.04*1080)`). At 1080x1920 the margin is also 43. `bottom-left` gives `x=43:y=main_h-overlay_h-43`. `center` gives `x=(main_w-overlay_w)/2:y=(main_h-overlay_h)/2`.
  - `test_xy_override`: `x=100, y=200, anchor="bottom-right"`, then `x=100:y=200`.
  - `test_width_fraction_and_pixels`: an image overlay with `width=0.25` at 1920 wide gives `scale=480:-1`. `width=300` gives `scale=300:-1`.
  - `test_svg_rasterized_at_onscreen_size`: an SVG (viewBox 400x100) with `width=0.25` at 1920x1080 calls `rasterize` with `width=480, height=120`. The cache path matches `graphics/cache/<stem>_<10 hex>_480x120.png`. There's no `scale=` in its chain.
  - `test_image_input_flags`: `.png` gives inputs `["-loop", "1", "-t", "5.000", "-i", path]`. `.webm` gives `["-c:v", "libvpx-vp9", "-i", path]`.
  - `test_opacity_and_fades`: `opacity=0.7, fade_in=0.25, fade_out=0.5` on a window 4 to 9 s gives a chain containing, in this order: `format=rgba`, `colorchannelmixer=aa=0.7`, `fade=t=in:st=4.000:d=0.250:alpha=1`, `fade=t=out:st=8.500:d=0.500:alpha=1`.
  - `test_watermark_first_and_full_length`: with one other overlay and `watermark={"file": "logo.svg"}`, `output_duration=12` gives the watermark as input 1, its window `between(t,0.000,12.000)`, and the other overlay drawn on top of it (its overlay filter takes the watermark's output label).
  - `test_window_clamped_to_end` *(Review Focus 3)*: a watermark `to=30` and an overlay at 10 s lasting 5 s, with `output_duration=12`, both end at `12.000`. The fade-out `st` is `12 - fade_out`.
  - `test_caption_zone_warning` *(Review Focus 4)*: a `bottom-left` graphic with `subtitles=True` gives one warning mentioning the file name. `top-right` gives none, and `subtitles=False` gives none.
  - `test_brand_resolution`: with `VIDEO_USE_BRAND` pointing at a temp dir holding `logo.png`, `resolve_file("brand:logo", ...)` returns it. `brand:missing` raises `FileNotFoundError`. The `brand.json` watermark defaults override the built-in fallbacks, and EDL keys override `brand.json`.

- [ ] **Step 2: Run them to see them fail.** Run: `.venv/Scripts/python.exe -m unittest tests.test_overlays -v`. Expected: errors, because the module doesn't exist.

- [ ] **Step 3: Implement `helpers/overlays.py`.**
  - Per-overlay chain order: `setpts=PTS-STARTPTS+{t}/TB`, then (only if any new key is used) `format=rgba`, `scale=W:-1` or `-1:H` (not for SVGs, which are already sized; with both `width` and `height`, `scale=W:H:force_original_aspect_ratio=decrease`), `colorchannelmixer=aa=`, then the fades.
  - Overlay filter: `overlay=x=..:y=..:enable='between(t,..)'`, and `x`/`y` are left out entirely for old-style entries.
  - Clamp `end = min(start + duration, output_duration)`.
  - Caption zone: an overlay counts as in the zone if its anchor's vertical part is `bottom` (or `left`/`right`/`center` with a known pixel height whose bottom edge falls below `0.8 * frame_h`), or if an explicit `y` puts its bottom edge below `0.8 * frame_h` when the height is known.
  - SVG on-screen size: `svg_still.target_size(svg, W or None, H or None)` with the fractions converted to pixels first.

- [ ] **Step 4: Run the tests.** Expected: all pass.

- [ ] **Step 5: Commit.** `git add helpers/overlays.py tests/test_overlays.py && git commit -m "Add overlays.py: positioned, faded, sized overlays and watermark"`

---

### Task 3: Wire `overlays.py` into `render.py`

**Files:**
- Modify: `helpers/render.py`: `build_final_composite` (currently around lines 694-770) and `main()` (step 4, "Composite")
- Test: `tests/test_render_graphics.py`

**Interfaces:**
- Consumes: `overlays.plan_overlays`, `OverlayPlan` (Task 2).
- Produces: `build_final_composite(base_path, overlays, subtitles_path, out_path, edit_dir, watermark=None) -> None`. Same behaviour as before when `watermark is None` and the overlays are old-style.
- Produces: `probe_video(path: Path) -> tuple[int, int, float]` in `render.py`: width, height and duration via ffprobe.
- Produces: `check_overlay_alpha(path: Path) -> None` in `overlays.py`. For `.webm`, ffprobe stream tag `ALPHA_MODE` (any case) must be `1`. For `.mov`, `pix_fmt` must contain `a` (`yuva*`, `argb`, `rgba`, `bgra`...). Otherwise it raises `RuntimeError(f"{path.name} has no alpha channel: re-render it with transparency (HyperFrames: --format webm)")`. Skipped for overlays with `"opaque": true`.

- [ ] **Step 1: Write the failing tests** in `tests/test_render_graphics.py` (skip the class if `ffmpeg` isn't on PATH; Chrome-dependent cases skip like Task 1). Each test builds a 1280x720, 3 s base with ffmpeg: `-f lavfi -i color=c=0x204060:s=1280x720:d=3:r=25 -f lavfi -i anullsrc=r=48000:cl=stereo -shortest -c:v libx264 -pix_fmt yuv420p -c:a aac`. Then it calls `render.build_final_composite` and grabs frames with `ffmpeg -ss T -i out -frames:v 1 f.png` for PIL checks.
  - `test_old_overlay_still_works`: a full-frame opaque red `.mp4` overlay from 1 to 2 s. The frame at 1.5 s is red at the centre; the frame at 0.5 s is the base colour.
  - `test_png_watermark_top_right`: a 100x50 opaque green PNG, `watermark={"file": png, "width": 100, "margin": 20, "opacity": 1}`. The frame at 1.0 s has pixel `(1280-20-50, 20+25)` green (within 16 per channel), and pixel `(640, 360)` is the base colour.
  - `test_svg_overlay_faded` (needs Chrome): an SVG with a white rect fills the frame (`viewBox 0 0 16 9`, `width=1.0`), window 0.5 to 2.5 s, `fade_in=0.5`. Centre luminance at 0.6 s is lower than at 1.5 s, and at 1.5 s it's above 240.
  - `test_webm_without_alpha_fails` *(Review Focus 5)*: an opaque VP9 `.webm` (`-c:v libvpx-vp9`, no alpha) as an overlay raises `RuntimeError` containing `"no alpha channel"`.
  - `test_webm_with_alpha_keeps_transparency`: a VP9 webm made from `color=c=red@0.0` with a 100x100 opaque box drawn by `drawbox`, encoded `-c:v libvpx-vp9 -pix_fmt yuva420p -auto-alt-ref 0`. In the composite, a pixel outside the box shows the base colour, not black.

- [ ] **Step 2: Run them to see them fail.** Run: `.venv/Scripts/python.exe -m unittest tests.test_render_graphics -v`. Expected: `TypeError` (unexpected `watermark` argument) or wrong pixels.

- [ ] **Step 3: Change `build_final_composite`.**
  - Probe the base with `probe_video`.
  - Run `check_overlay_alpha` for each `.webm`/`.mov` overlay.
  - Call `plan_overlays(overlays, w, h, dur, edit_dir, watermark, subtitles=has_subs)` and print each warning.
  - Build the `-filter_complex` from `plan.filters`, then the subtitles step on `plan.out_label` (unchanged text), else `null[outv]`.
  - Keep the rest of the ffmpeg command as it is. The "nothing to do" fast path now also requires `watermark` to be falsy.
  - In `main()`, pass `edl.get("watermark")` to both `build_final_composite` calls.

- [ ] **Step 4: Run the whole suite.** Run: `.venv/Scripts/python.exe -m unittest discover -s tests`. Expected: everything passes, including the existing caption/fps/orientation tests.

- [ ] **Step 5: Commit.** `git add helpers/render.py helpers/overlays.py tests/test_render_graphics.py && git commit -m "render: positioned SVG/PNG overlays, transparent webm, watermark"`

---

### Task 4: Brand library and SKILL.md guidance

**Files:**
- Modify: `SKILL.md`: helpers list (after the `gen_music.py` bullet), EDL example and field notes (the `"overlays"` block), the Animations section (HyperFrames transparent webm), Self-eval, plus a new `## Vector graphics` section after `## Animations`
- Modify: `helpers/overlays.py`: add `init_brand(src_files: list[Path], palette: list[str] | None, fonts: list[Path] | None) -> Path`
- Test: `tests/test_overlays.py` (add cases)

**Interfaces:**
- Consumes: `svg_still.brand_dir` (Task 1).
- Produces: `init_brand(...)`. It creates `brand_dir()` and `fonts/`, copies the logo files (keeping their names) and fonts, and writes `brand.json` as `{"palette": [...], "fonts": [file names], "watermark": {"file": "brand:<first logo stem>", "anchor": "top-right", "width": 0.10, "opacity": 0.8, "margin": 0.04}}`, without overwriting an existing `brand.json` (only filling missing keys). Returns the brand dir. Exposed as the CLI `python helpers/overlays.py init-brand LOGO... [--palette "#hex,#hex"] [--font FILE ...]`.

- [ ] **Step 1: Write the failing tests:**
  - `test_init_brand_creates_library`: with `VIDEO_USE_BRAND` set to a temp dir whose name contains a space, `init_brand([logo.svg, logo-white.svg], ["#112233"], [font.ttf])` copies all three files and writes `brand.json` whose `watermark.file == "brand:logo"`.
  - `test_init_brand_keeps_existing_json`: an existing `brand.json` with `watermark.opacity = 0.5` keeps `0.5` after a second `init_brand`.

- [ ] **Step 2: Run them to see them fail.**

- [ ] **Step 3: Implement `init_brand` and the CLI subcommand.**

- [ ] **Step 4: Update SKILL.md.** The content, from the spec (match the file's existing tone and tightness):
  - **Helpers list:** `svg_still.py` (SVG to transparent PNG at an exact size) and `overlays.py init-brand` (store the user's logos, palette and fonts once).
  - **EDL:** document `anchor`, `margin`, `x`/`y`, `width`/`height`, `opacity`, `fade_in`/`fade_out`, `opaque`, the `.svg`/`brand:` file forms, and the top-level `watermark` key with an example.
  - **`## Vector graphics` section:**
    - The watermark is added **only when the user asks**, and is never suggested by default.
    - The first time a logo is needed: ask for the logo files (and whether there's a light/dark pair), palette and font files, then run `init-brand`.
    - Per-video graphics are written as SVG into `<edit>/graphics/`. Palette and fonts come from the conversation or `brand.json`, never assumed.
    - Animated graphics: a HyperFrames slot inlines the same SVG, puts each animatable part in its own `<g id>`, and renders `--format webm`. Build slots in parallel (Hard Rule 10).
    - Keep graphics out of the bottom ~20% when captions are on, and out of the 9:16 platform UI zones.
    - Short text, readable at 1x.
    - Strong at flat/geometric design. For detailed illustration, offer Figma vector generation or a user-supplied SVG.
  - **Animations section:** a `.webm` overlay must have alpha or the render fails; set `"opaque": true` only for deliberately opaque clips.
  - **Self-eval:** for every overlay window, `timeline_view.py` a frame and check the graphic is present, sharp, in place and not covering captions.

- [ ] **Step 5: Run the whole suite and commit.** Run: `.venv/Scripts/python.exe -m unittest discover -s tests`. Expected: all pass. Then `git add SKILL.md helpers/overlays.py tests/test_overlays.py && git commit -m "Brand library and SKILL.md guidance for vector graphics"`

---

### Task 5: End-to-end check on a real edit

**Files:** none committed. This is a check in a temp folder.

- [ ] **Step 1:** In a temp edit folder, write a 5-second `edl.json` against any local clip (or the generated base from Task 3), with a still SVG lower-third (`bottom-left`, `width=0.45`, fades 0.25), a `watermark` using a test logo SVG, and `--build-subtitles` off. Run `render.py edl.json -o out.mp4 --preview`.
- [ ] **Step 2:** Pull frames at the lower-third's middle and outside its window with `timeline_view.py` (or `ffmpeg -ss`), `Read` them, and confirm: the logo is sharp in the top-right, the lower-third appears and fades, and nothing is cropped. Report what you saw. Nothing is committed in this task.
