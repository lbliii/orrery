# Orrery design system

Layered inventory of the night-observatory UI. Soft bind: product nouns stay
celestial; structural classes stay plain. See [`identity.md`](./identity.md).
Motion beats: [`motion.md`](./motion.md). Freeze: [#472](https://github.com/lbliii/orrery/issues/472).

```mermaid
flowchart TB
  tokens[Tokens]
  atmosphere[Atmosphere]
  primitives[Primitives]
  components[Components]
  widgets[Widgets]
  layouts[Layouts]
  templates[Templates and partials]
  tokens --> primitives
  tokens --> atmosphere
  primitives --> components
  components --> widgets
  components --> layouts
  atmosphere --> templates
  layouts --> templates
  widgets --> templates
```

Live CSS is layered files under [`static/css/`](../../static/css/). Sole `:root`
catalog: [`tokens.css`](../../static/css/tokens.css). Shim:
[`static/styles.css`](../../static/styles.css) `@import`s the layers. Mock twin:
[`design/styles.css`](../../design/styles.css) (frozen reference, not live).

| Layer | Path |
| --- | --- |
| Tokens | [`static/css/tokens.css`](../../static/css/tokens.css) |
| Base | [`static/css/base.css`](../../static/css/base.css) |
| Atmosphere | [`static/css/atmosphere.css`](../../static/css/atmosphere.css) |
| Primitives | [`static/css/primitives.css`](../../static/css/primitives.css) |
| Components | [`static/css/components.css`](../../static/css/components.css) |
| Widgets | [`static/css/widgets.css`](../../static/css/widgets.css) |
| Layouts | [`static/css/layouts.css`](../../static/css/layouts.css) |
| Motion | [`static/css/motion.css`](../../static/css/motion.css) |

Taste over kit. No ChirpUI names. No `.p-4` utilities. Later CSS does not
invent brand hex or raw `80` / `180` / `280` / `360ms`.

## 1. Tokens

Read the current values from [the root catalog](../../static/css/tokens.css).
The roles below stay the same when the theme changes.

### Color

| Token | Role |
| --- | --- |
| `--void` | Page depth |
| `--night` | Panel fill |
| `--night-2` | Raised fill |
| `--signal` | Primary text |
| `--fog` | Secondary text |
| `--mist` | Tertiary text |
| `--brass` | Lock, commit, brand accent |
| `--brass-dim` | Dimmed brass |
| `--phosphor` | Verified / live / gate-pass |
| `--danger` | Fail / forge reject |
| `--ink` | Dark writing / warm surface ink |
| `--line` | Hairline |
| `--glass` | Frosted surface |

### Type

| Token | Role |
| --- | --- |
| `--font-display` | Chrome |
| `--font-body` | Prose |
| `--font-mono` | Machine |
| `--text-kicker` | Uppercase labels |
| `--text-body` | Body size |
| `--text-mono` | Machine size |
| `--text-mono-dense` | Dense machine / code |
| `--text-prose-h2` | Prose section heading |
| `--text-prose-h3` | Prose subsection heading |
| `--text-lede` | Supporting paragraph |
| `--leading` | Body line-height |

The guide, trust pages and receipt checker share one introduction. Tune
`--title-min`, `--title-max`, `--title-weight`, `--title-tracking`,
`--heading-leading` and `--text-intro` together. The orbital illustration
inherits the action color through a mask. Check long titles and narrow
screens as well as the desktop composition.

No `xs`–`3xl` type ramp. `.prose` / `.sample` primitives in [#501](https://github.com/lbliii/orrery/issues/501).

### Space

Use the shared `--space-1` through `--space-5` scale inside primitives.

### Shape

| Token | Role |
| --- | --- |
| `--radius` | Sharp instrument edge |
| `--radius-orb` | Disks / live-dot |
| `--stroke` | Hairline width |

### Motion

| Token | Beat |
| --- | --- |
| `--tick` | Press |
| `--flash` | Copied / short fades |
| `--settle` | Arrive / settle |
| `--seal` | Seal / reveal edges |
| `--ease` | Shared curve |

### Glow / z

| Token | Role |
| --- | --- |
| `--glow-brass` | Orb / brass halo |
| `--glow-phosphor` | Sealed receipt halo |
| `--z-cosmos` | Sky stack (`0`) |
| `--z-shell` | Content above sky (`1`) |

Do not tokenize orb coordinates, constellation `--step`, theme modes, or
`--chirpui-*`.

## 2. Atmosphere

Global, non-interactive sky in [`pages/_layout.html`](../../pages/_layout.html):

- `.cosmos`, `.cosmos-milky`, `.cosmos-dust`
- `.cosmos-stars`, `.cosmos-stars-far|mid|near`
- `.cosmos-meteor`, `.cosmos-vignette`

Effects must fade to transparent before any clip edge. Prefer soft masks over
hard `overflow: hidden` when glows extend past a box.

## 3. Primitives

| Class | Role |
| --- | --- |
| `.brand` | Wordmark |
| `.kicker` | Uppercase section label |
| `.lede` | Supporting paragraph |
| `.muted` | De-emphasized copy |
| `.mono` | Machine strings |
| `.btn`, `.btn-ghost`, `.btn-brass` | Actions |
| `.pill`, `.pill-ok\|pay\|free\|fail\|priv` | Status chips |
| `.price` | Commerce emphasis |
| `.field` | Shared form control (also `.resolve-row` / `.lookup` inputs) |
| `.alert` | Fail / status line (`--danger`) |
| `.stack` | Vertical gap via `--space-2` |
| `[x-cloak]` | Hide Alpine until ready |
| `[hidden]` | `display: none !important` — wins over `.star-row` grid |
| `.table-row-link` | Clickable row / row-shaped link |
| `.prose` | Markdown body (Patitas wrapper; `#499`) |
| `.sample`, `.sample.dense` | Code / JSON samples (Rosettes wrapper; `#499`) |
| `a` | Link (inherits; brass on hover) |

## 4. Components

Reusable across routes:

| Class | Role |
| --- | --- |
| `.topbar`, `.nav`, `.footer`, `.footer-cluster`, `.skip-link` | Chrome |
| `.panel` | Glass content block |
| `.lookup`, `.resolve-row` | Lookup form row |
| `.meta-list` | Label → value rows |
| `.record-table` | Tabular records (not the `/resolve` hit list) |
| `.resolve-hits`, `.resolve-hit` | Resolve live-zone stacked plates (#528) |
| `.table-scroll` | Horizontal overflow wrapper for wide tables |
| `.steps` | Numbered how-it-works list |
| `.live-dot` | Live indicator |
| `.legend` | Graph key |

## 5. Widgets (signature)

| Widget | Role | Primary route |
| --- | --- | --- |
| `.orb-stage` / `.orb-svg` | Brand visual anchor | `/` |
| `.receipt` + `[data-receipt]` seal states | Envelope proof | `/stars` |
| `.verify-ok` / `.verify-fail` | Seal result | `/stars` |
| `.constellation` + SVG motion | Drawn policy graph | `/constellations` |
| `.gaze-nodes` / `.gaze-node` / `.gaze-hits` | Discovery workbench | `/gaze` |
| `.feed` / `.activity*` | Live invocations | `/` |
| `[data-digest].value-settled` | Resolve settle flash | `/resolve` |
| `.resolve-demo` | Home resolve affordance | `/` |

## 6. Layouts

| Class | Role |
| --- | --- |
| `.shell` | Centered content column |
| `.hero`, `.hero-copy`, `.hero-actions` | Landing composition |
| `.ns-hero`, `.detail-hero`, `.console-head` | Page intros |
| `.section` | Content section |
| `.detail-grid`, `.ns-grid` | Multi-column bodies |
| `.gaze-bench` | Gaze workbench (nodes, query, results) |
| `.featured` | Emphasized ns-grid cell |
| `.catalog-*`, `.star-*` | Public sky / star field guide |

## 7. Templates / partials

| Kind | Path |
| --- | --- |
| Layout | [`pages/_layout.html`](../../pages/_layout.html) |
| Nav context | [`pages/_context.py`](../../pages/_context.py) |
| Surfaces | [`pages/page.html`](../../pages/page.html), `pages/{gaze,resolve,stars,constellations,namespaces}/` |
| Partial | [`pages/_feed.html`](../../pages/_feed.html) |
| Frozen reference | [`design/`](../../design/), [`design/v1-night-gold/`](../../design/v1-night-gold/) |

## Route matrix

| Route | Layout | Widgets |
| --- | --- | --- |
| `/` | `.hero` + `.section` | `.orb-stage`, `.resolve-demo`, `.feed` |
| `/gaze` | `.console-head` + `.gaze-bench` | `.gaze-nodes`, `.gaze-hits` |
| `/resolve` | `.console-head` + `.stack` | `.lookup`, stacked `.resolve-hit` plates; no explainer footer |
| `/stars` | `.catalog-hero` + `.catalog-layout` | `.star-row` |
| `/star/*` | `.star-page` 2-col (body + action rail) | `.receipt`, Copy MCP; no section TOC |
| `/constellations` | `.catalog-hero` + `.catalog-layout` | `.star-row` |
| `/constellations?name=` | `.console-head` + `.detail-grid` | `.constellation`, `.legend` |
| `/namespaces` | `.ns-hero` + `.ns-grid` | (compositional only) |
| `/console` | Chirp-owned ops reliability console | Footer **Ops · console** only; not primary nav |

## Effects + responsive contract

1. **No hard glow clips.** Signature glows (orb, constellation wash, receipt
   seal) fade with a soft mask or stay inside a box that does not cut them
   into a rectangle.
2. **Hero stays one composition.** Cap tall viewports; anchor the orb to the
   copy cluster, not the viewport top.
3. **Breakpoints**
   - `max-width: 860px` — stack grids, denser orb, single-column forms
   - `861px–1100px` / `min-width: 1400px` — orb scale/placement
   - `min-height: 960px` — center hero composition
4. **Motion** — sparse named beats; all continuous animations honor
   `prefers-reduced-motion: reduce`. See [`motion.md`](./motion.md).
5. **Wide tables** — wrap `.record-table` in `.table-scroll` so narrow
   viewports scroll horizontally instead of blowing the shell.

## Chrome / nav

Primary nav: **Product ▾** (native `<details class="nav-dropdown">`) + **Connect**
(`.btn.nav-cta`). Nav state lives in [`pages/_context.py`](../../pages/_context.py)
(`nav.product` + per-route flags). Product children include `/star/*`.

- **Product menu stays closed on load.** Never set `open` on `<details>` because
  a child route is current; highlight the trigger with `.is-active` via
  `nav.product` instead.
- **Dismiss:** Alpine on the details only — `@click.outside` and
  `@keydown.escape.window` remove `open`. Not in `motion.js`.
- **Connect CTA:** `.nav a.btn` / `.nav-cta` resets text to `--ink` on brass
  (`.nav a { color: var(--mist) }` must not win).
- **Skip link:** `.skip-link` → `#main`, visually hidden until `:focus`.

## Footer

Brand line once: **Orrery · skills you point at, not install.** Three named
clusters (`.footer-cluster`), not a middot soup:

| Cluster | Links |
| --- | --- |
| Loop | Gaze · Resolve · Stars · Constellations · Receipts |
| Legal | Security · Privacy · Terms · Contact |
| Agents | Connect · `llms.txt` · Ops · console |

Page-level `footer_note` / `footer_meta` overrides are ignored — the shell owns
the footer copy.

## `/console` note

`/console` is Chirp host **ops** (`mount_console`), not a product surface.
Product routes sit under the Product dropdown; the **Agents** footer cluster
links **Ops · console**. Product trust is the Resolve/Star oracle pill. Orrery
does not restyle Chirp console chrome unless a theming hook lands upstream.

## Preview and compare themes

After setting up the development environment, run `./studio.sh` from the
repository root. It uses uv to prepare the same Plume revision as visual review
and install Chromium, or uses your `PLUME` executable if set. Click an element,
open **Trace styles** and select a token. Use **Compare live** to see
Receipts and the mobile Guide while editing. Undo or reset to discard a trial.
Only **Review** followed by **Apply to source** writes local CSS. Stop with Ctrl-C.

Run the Plume CLI in a separate environment to keep the app's runtime pin intact.
From the Plume checkout run `uv venv --python 3.14 .venv-visual`,
`uv pip install --python .venv-visual/bin/python -e '.[visual]'`,
`.venv-visual/bin/playwright install chromium` and
`export PLUME="$PWD/.venv-visual/bin/plume"`. In the Orrery checkout run the following.

```sh
.venv/bin/python scripts/theme_preview.py preview
.venv/bin/python scripts/theme_preview.py preview --set='--brass=#77d8bf'
.venv/bin/python scripts/theme_preview.py record
.venv/bin/python scripts/theme_preview.py check
.venv/bin/python scripts/theme_preview.py stress
```

The stress check uses `[tool.plume.stress]` to exercise compact and roomy themes.
Change `--space-unit` to adjust the spacing scale. Body and compact type defaults feed the lede and dense labels.
Review `.plume-theme/stress/index.html` or the PR's `theme-stress` artifact.
The check covers overflow, clipping, contrast on solid backgrounds, heading emphasis
and keyboard focus. Check artwork and reading order by eye. Use `"$PLUME" css --sprawl`
to review repeated and rarely used tokens before consolidating them.

Use the same isolated Plume installation to trace CSS changes from the repository root.

```sh
"$PLUME" css --impact=--brass
"$PLUME" css --json > /tmp/orrery-css.json
```

The CSS graph and theme preview share the source list in `[tool.plume.design]`.
The selection follows the live static styles and templates, excluding archived design mockups. For example, brass affects the account card shadow through `--glow-brass`.
The preview report shows potential consumers alongside the rendered differences.
Use `--at FILE:LINE:COLUMN` with `--set=--brass=VALUE` and a new
`--output .plume-theme/trial` directory to test a source edit without overwriting the originals.


The disposable browser test host serves receipts, the guide and security pages
with publishing disabled. Preview changes exist only during capture. Compare
phone and desktop in `.plume-theme/preview/index.html`. Keep accepted changes in
`static/css/tokens.css`. The preview table in `pyproject.toml` is an example.

Record once on a reviewed checkout. Run check after edits and inspect
`.plume-theme/check/index.html`. Keep the same Chromium version and fonts.
Use `--baseline DIR` to keep a reference outside the ignored `.plume-theme/`
directory. Review all differences before using `record --replace`.

### Visual review in CI

Every non-draft pull request compares the proposed merge with its base in the
same Chromium installation. The check uses a temporary reference. No local
screenshots are committed or used by CI.

If pixels change, open **Visual approval** in the GitHub Actions run summary.
Download the linked archive, extract it and open `index.html`. Check each
marked screen in **Compare** and **Difference**. Reports expire after 14 days.

- For an unintended difference, push a fix.
- For an intentional difference, a maintainer with write access can copy the
  approval comment from the summary to the PR and choose **Re-run failed jobs**.
  The summary includes a terminal command for both actions.
- A new capture or commit requires a fresh decision. Broken captures and
  horizontal overflow require fixes. Merging makes the reviewed styles the
  starting point for the next PR.
