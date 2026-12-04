# Icons

## Origin

The menu bar glyph is the app logo's microphone (packaging/AppIcon-source.webp)
reduced to a one-colour template image: a solid capsule with the text-cursor
«I» cut out, a U-shaped stand, a stem and a flat base. The logo's metal,
mesh and green LED are dropped: they don't survive 16 px, and a coloured dot
reads as a notification badge in the menu bar. Everything else in the menu bar
and the Settings window stays SF Symbols, so the glyph is built to SF Symbols'
own measurements at the size the app draws them.

## Rules

- Canvas: `viewBox="0 0 14 17"`, 1 unit = 1 pt. That is the image box of SF
  Symbol `mic` at 14 pt regular (`menubar_view.SYMBOL_PT`), so the glyph
  replaces it without moving anything. Ink area x 2.1–11.9, y 1.5–16, like
  SF `mic` (10 × 14.5 pt).
- Construction: one filled compound path (strokes outlined, cut-outs made by
  boolean subtraction), black, used as a template image: macOS tints it for
  light, dark and tinted menu bars.
- Weight: 1.0 pt lines (SF Symbols regular at 14 pt, measured).
- Capsule: solid, x 4.25–9.75, y 1.5–10.5, radius 2.75 (5.5 × 9 pt; SF's
  hollow capsule is 5 × 9).
- I-beam cut: serifs 2.8 wide, bars 1.0 thick with round ends, stem 1.0, from
  y 3.4 to 8.6, centred on x 7. At least 1.1 pt of capsule stays around it.
- Stand: U-arc of path radius 4.4 around (7, 8.25) with straight sides up to
  y 6.6, round caps; stem x 7 from y 12.65 to 15.2, flat; base a 7 × 1 pt
  rectangle at y 15–16, flat ends — all as in SF `mic`.
- Gaps: at least 1.0 pt between separate parts (capsule ↔ arc is 1.15
  sideways, 1.65 below), so nothing fills in at 1× scale.
- Paused: the same glyph with a slash from (1.5, 2.6) to (12.6, 13.9), 1.0 pt
  with round caps, and a 0.8 pt gap cut on both sides (SF `mic.slash` cuts
  about 0.5; 0.8 keeps the cut open at 1×).

## Pipeline

```js
// node, with paper and paperjs-offset installed in a temp folder
import paper from "paper";
import { PaperOffset } from "paperjs-offset";

paper.setup(new paper.Size(14, 17));
const W = 1.0, GAP = 0.8, CX = 7;

const stroke = (path, cap = "round") => {
  const o = PaperOffset.offsetStroke(path, W / 2, { cap, join: "round" });
  path.remove();
  return o;
};
const unite = (items) => items.reduce((a, b) => { const u = a.unite(b); a.remove(); b.remove(); return u; });

function stand() {
  const arc = new paper.Path();
  arc.add(new paper.Point(CX - 4.4, 6.6));
  arc.add(new paper.Point(CX - 4.4, 8.25));
  arc.arcTo(new paper.Point(CX, 12.65), new paper.Point(CX + 4.4, 8.25));
  arc.add(new paper.Point(CX + 4.4, 6.6));
  const stem = new paper.Path.Line(new paper.Point(CX, 12.65), new paper.Point(CX, 15.2));
  const base = new paper.Path.Rectangle({ from: [CX - 3.5, 15], to: [CX + 3.5, 16] });
  return unite([stroke(arc), stroke(stem, "butt"), base]);
}

function ibeam(cx, top, bottom, serif, t) {
  const s1 = new paper.Path.Rectangle({ from: [cx - serif / 2, top], to: [cx + serif / 2, top + t], radius: t / 2 });
  const s2 = new paper.Path.Rectangle({ from: [cx - serif / 2, bottom - t], to: [cx + serif / 2, bottom], radius: t / 2 });
  const st = new paper.Path.Rectangle({ from: [cx - t / 2, top + t / 2], to: [cx + t / 2, bottom - t / 2] });
  return unite([s1, s2, st]);
}

function mic() {
  const caps = new paper.Path.Rectangle({ from: [4.25, 1.5], to: [9.75, 10.5], radius: 2.75 });
  const i = ibeam(CX, 3.4, 8.6, 2.8, 1.0);
  const body = caps.subtract(i);
  caps.remove(); i.remove();
  return unite([body, stand()]);
}

function slashed(g) {
  const a = new paper.Point(1.5, 2.6), b = new paper.Point(12.6, 13.9);
  const cut = PaperOffset.offsetStroke(new paper.Path.Line(a, b), W / 2 + GAP, { cap: "butt" });
  const line = PaperOffset.offsetStroke(new paper.Path.Line(a, b), W / 2, { cap: "round" });
  const out = g.subtract(cut).unite(line);
  g.remove(); cut.remove(); line.remove();
  return out;
}

const svg = (item) =>
  `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 14 17" width="14" height="17">` +
  `<path d="${item.pathData}" fill="#000"/></svg>`;
// svg(mic()) → jvt.mic, svg(slashed(mic())) → jvt.mic.slash
```

## Sizes

Shown only in the menu bar status item at 14 pt (14 × 17 pt image, 2× on
Retina). Gaps are checked at 1× (17 px tall), where an external monitor shows
them. There is no other size.

## Decisions

- The glyphs live as SVG text in `menubar_glyphs.py`, not as files:
  `scripts/build_dmg.py` bundles only top-level `*.py`, `LICENSE` and
  `sounds/`. NSImage reads SVG data directly (macOS 14+).
- Solid capsule (variant B) chosen over a hollow capsule with an «I» inside
  (the «I» smeared at 1×) and over adding the LED dot (a 1-pixel speck at 1×,
  collides with the slash).
- Only the idle (`mic`) and paused (`mic.slash`) frames use the brand glyph.
  Recording (level bars), calls (phone), transcribing (waveform), done
  (checkmark), downloading and error keep SF Symbols: they say what is
  happening, and a microphone in all of them would blur that.
- If the SVG fails to load, the frame falls back to SF `mic`.

## Neighbours

Render new glyphs beside SF `mic`, `wifi`, `battery.75percent` and
`speaker.wave.2` at 14 pt regular, on light, dark and a tinted bar.
