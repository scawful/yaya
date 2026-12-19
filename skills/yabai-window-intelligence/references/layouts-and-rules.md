# Layouts, Geometry, and Rule Conventions

## Usable Work Area
`yabai-wm` queries `external_bar` (e.g., `all:28:0`), `top_padding`, `bottom_padding`, `left_padding`, `right_padding`, and `window_gap` directly from the live `yabai` daemon so computed frames never overlap SketchyBar or display edges.

## Layout Presets (`yabai-wm arrange <preset>`)
| Preset | Best For | Key Flags |
| --- | --- | --- |
| `side-by-side` | Code + browser, diffing, pair workflows | `--ratio 0.5` (or `0.6`), `--windows` / `--apps` |
| `focus-and-stack` | Primary editor left, secondary terminals/docs stacked right | `--ratio 0.6` |
| `tri-pane` | Editor left, preview top-right (55%), logs bottom-right (45%) | `--ratio 0.55` |
| `grid` | Comparing 3–6 windows equally | auto `ceil(sqrt(N))` columns |
| `center` | Focused reading/modal review | `--width-frac 0.75 --height-frac 0.80` |
| `pip` | Picture-in-picture corner float (sets `sub-layer=above`) | `--corner bottom-right --width-frac 0.28 --height-frac 0.28` |
| `tile-bsp` | Native yabai BSP tiling + `--balance` | `--space` / `--lease` |

## 2D Occlusion & Computer-Use Readiness
- Windows on the same Space are z-ordered by `(sub-layer rank [above=2, normal=1, below=0], has-focus, yabai query order)`.
- `occluded_pct` is computed via exact sweep-line union area of higher-z overlapping windows.
- `computer_use_ready` is `true` iff the window is not minimized, not hidden, at least `40x40`, has a valid PID, and `occluded_pct < 50%`.

## Rule Hygiene
- Always use `yabai-wm rules add --label <slug> --app "^AppName$" ...` (creates `agent-wm-<slug>`).
- Clean up stale agent rules with `yabai-wm rules prune-agent`.
- Never remove `barista-level-base`, `barista-default-*`, `barista-level-*`, or `barista-agent-*` rules.
