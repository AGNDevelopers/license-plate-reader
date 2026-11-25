# Plate reader UI: match Zone Director / Scene Intelligence (spec, 2026-11-25)

Goal: the tool pages (`/app` and `/history`) look like the other platform consoles.
**The landing page `/` (`web/index.html`) and `web/base.css` stay exactly as they are.**

Sources this was taken from (read them for detail):
- Zone Director `index.html` on branch `origin/local`:
  `C:\Users\user\Documents\GitHub\cctv_intelligence_platform\zone-director\zone-director`
  (`git show origin/local:index.html`; see `renderSidebar`, `renderHeader`, `renderApp`, ~line 3626-7000).
- Scene Intelligence `dwell.html`:
  `C:\Users\user\Documents\GitHub\cctv_intelligence_platform\scene-intelligence\dwell.html`
  (`--si-*` tokens at the top; nav rail `#siNavRail`, ~line 146).
Both use the same shell and palette: SI copied ZD's.

## Constraints that still apply (from CLAUDE.md)
- Fully offline: no CDN. ZD and SI use Tailwind and Bootstrap Icons from CDN or vendored JS; LPR must not.
  Write plain CSS in a **new** stylesheet (e.g. `web/console.css`, served at `/assets/console.css`),
  loaded only by app.html and history.html. Don't edit base.css (the landing page uses it).
- Icons: copy Bootstrap Icons (MIT) from ZD's `bootstrap-icons/` folder (css + `fonts/*.woff2`) into
  `web/icons/` with its licence, and serve it locally. Fix the font URL in the CSS if the path changes.
- Font: **Inter** (SI's font; already bundled in `web/fonts/inter.woff2`). Plates in JetBrains Mono (bundled).
  Archivo stays on the landing page only.
- Plain language, no vendor/platform names in the UI. **Decided by the user (2026-11-25): no brand line,
  no "Powered by ..." anywhere.** ZD's sidebar shows "Powered by AIRA" under its name: drop that line, or use
  a neutral descriptor such as "Vehicle plate reader".
- **Copy the design only; retain all information and content.** Every piece of text, stat, control,
  setting, explanation and tooltip that exists today stays (it may move into the new layout, not
  disappear). Keep every existing feature, element id and deep link (`/app#photos|#drive-by|#video|#camera`,
  `#sim`, `#runall`, `#webcam`) working. This is a reskin plus a new shell, not a rewrite of the logic.

## Tokens (Tailwind values the consoles use, as CSS variables)
| Token | Value | Used for |
|---|---|---|
| `--page` | `#0f172a` | page background; inputs/insets inside cards |
| `--chrome` | `#0b1220` | sidebar and top header |
| `--card` | `#1e293b` | cards, panels, dialogs |
| `--line` | `rgba(255,255,255,.10)` | borders (lighter dividers `.05`) |
| `--hover` | `rgba(255,255,255,.05)` | hover fill (`.10` stronger) |
| `--accent` | `#2563eb` (hover `#3b82f6`) | primary buttons |
| `--accent-text` | `#60a5fa` (`#93c5fd` softer) | active nav text, page label, links |
| `--accent-soft` | `rgba(37,99,235,.20)` + border `rgba(59,130,246,.30)` + glow `0 0 10px rgba(59,130,246,.15)` | active nav pill / toggles on |
| `--text` | `#ffffff`; body `#d1d5db`; secondary `#9ca3af`; muted `#6b7280`; faint `#4b5563` | text levels |
| `--ok` | `#22c55e` / text `#4ade80`, soft bg `rgba(34,197,94,.15)`, border `rgba(34,197,94,.30)` | confirmed plate, online |
| `--warn` | `#f59e0b` / text `#fbbf24`, soft bg `rgba(245,158,11,.20)`, border `rgba(245,158,11,.30)` | needs checking, badges |
| `--bad` | `#ef4444` / text `#f87171`, soft bg `rgba(239,68,68,.10)`, border `rgba(239,68,68,.30)` | watchlist hit, offline |

Shape and type: radius 8px (controls), 12px (buttons, nav, tiles), 16px (cards). Shadows: `0 10px 15px -3px rgba(0,0,0,.3)` on cards.
Body text 14px, small 12px. Section labels 10-11px, uppercase, letter-spacing .1em, weight 600, muted grey.
Page label above the title: 11px uppercase, letter-spacing .1em, `--accent-text`.

## Layout (ZD `renderApp` / SI nav rail)
```
+----------+-------------------------------------------------------------+
| [logo]   | READER (blue, small caps)             [sound] [export] [bell]|
| Plate    | Plate Reader                                                 |
| Reader   | Last updated 12:31:05                                        |
|----------+-------------------------------------------------------------+
| OPERATIONS                                                             |
| > Live reader     |  page content: cards on --page                     |
|   Needs checking ③|                                                    |
|   History         |                                                    |
|   Daily summary   |                                                    |
|   Settings        |                                                    |
|----------+                                                             |
| • Reader   Online |                                                    |
+----------+-------------------------------------------------------------+
```
- Sidebar: 240px, `--chrome`, right border `--line`, sticky full height. Top: 36px logo tile + name +
  one-line subtitle. "OPERATIONS" label. Nav buttons: icon + label, 10px x 14px padding, 12px radius;
  active = accent-soft pill; idle = secondary grey text, hover `--hover`. Badge: amber pill (count of
  plates needing a check). Footer: status dot with ping animation + "Reader" + "Online"/"Offline"
  (the existing `/api/health` ping), green or red.
- Header: `--chrome`, bottom border; left = page label + title + "Last updated"; right = compact
  controls (sound on/off, export, a bell that jumps to Needs checking with a red dot when any wait).
- Under 768px the sidebar becomes a horizontal row of tabs across the top, no logo or footer
  (as ZD and SI do).
- Suggested nav: Live reader (sources Photos / Drive-by / Video / Camera as a segmented control inside
  it), Needs checking (the review queue), History, Daily summary, Settings (a page, like ZD; or keep
  the dialog restyled as a card if that's much simpler).

## Components
- Card: `--card`, 1px `--line`, 16px radius, 16-20px padding, card title as a section label.
- Stat tiles (Activity): `--card` or `--page` inset, big number 24px semibold, label 12px secondary;
  the "need checking" tile in warn colours when > 0.
- Buttons: primary = `--accent`, white text, 12px radius, shadow; secondary = `--hover` fill + `--line`
  border; danger = bad soft bg + bad text.
- Inputs/selects: `--page` background, `--line` border, 8px radius, focus ring `rgba(59,130,246,.5)`.
- Segmented toggles (ZD cooldown style): container `--card` + `--line` + inner shadow; on = accent-soft.
- Plate log rows: left accent bar or soft row tint by state: confirmed = ok, needs check = warn
  (like ZD's restricted-hours notice), watchlist = bad (like ZD's negative-role banner: red border
  + glow). Plates in JetBrains Mono.
- Alert banner for watchlist hits: ZD `renderAlertBanner` style (red-900 bg, red border, glow).
- Dialogs: `--card`, `--line`, 16px radius, backdrop `rgba(0,0,0,.7)`.
- Toasts bottom-right (ZD `#toastHost`).
- Scrollbars: 6px, thumb `rgba(255,255,255,.2)`.

## Check when done
- Screenshot `/app` (each source) and `/history` beside ZD and SI at desktop and phone width.
- `/` looks pixel-identical to before (base.css untouched).
- Existing tests pass; offline check still passes (no external requests).
