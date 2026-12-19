---
name: yabai-window-intelligence
description: Use for intelligent macOS window management with yaya (Yet Another Yabai): compact scene/occlusion inspection, OS shell state (Launchpad/Mission Control/idle), offscreen CGWindowID capture, semantic AX trees/actions, non-activating HUD indicators, declarative layouts, workflow profiles (oracle-dev, review-swarm, studio), UUID snapshots, and Barista-safe rules.
---

# Yabai Window Intelligence (`yaya`)

## Surfaces
- CLI: `yaya` (`~/bin/yaya`, repo `/Users/scawful/src/lab/yaya`); pass `--compact` for low-token JSON.
- Slim MCP (4 tools): `yaya_observe`, `yaya_sandbox`, `yaya_layout`, `yaya_act` (compact JSON by default; `verbose: true` for raw fields).
- Barista persistent preferences: `~/.config/sketchybar/scripts/yabai_control.sh`.

## Workflow
1. **Observe live state first** (never trust cached inventories):
   `yaya --compact scene` or `yaya_observe(mode="scene")`; `yaya config get` / `yaya_observe(mode="config")`; check `yaya os-state` if Launchpad/Mission Control may be open.
2. **Inspect target & AX before clicking pixels**:
   `yaya --compact ax-tree <target> --interactive-only --query "<filter>"` or `yaya_observe(mode="ax_tree", target=..., query=...)`.
   Prefer `yaya ax-action` / `yaya_act(action="ax_action", ...)` over pixel guessing.
3. **Smart window, space, and config operations**:
   `yaya win focus|summon|scratchpad|swap|nudge`, `yaya space switch <index|label>`, `yaya space clean --dry-run`, `yaya config get|set|tune <razor|airy|focus|presentation>|export`.
   User defaults live in `~/.config/yaya/config.json` (`yaya init-config`); multi-harness MCP setup via `yaya wire --targets cursor,claude,codex`.
4. **Snapshot before mutating occupied user Spaces** (or use `profile apply`, which auto-snapshots):
   `yaya snapshot save <name>` / `yaya profile apply <name> --dry-run` / `yaya profile undo <name>`.
5. **Preview layouts, then apply**:
   `yaya arrange <preset> --space <n> --allow-occupied --dry-run`.

## Guardrails
- Never mutate non-leased occupied user Spaces without `--allow-occupied` and explicit user intent.
- Respect Barista's `sub-layer=below` convention and `locked_spaces` in `~/.config/sketchybar/state.json`.
- Agent rules must use `yaya rules add` (`yaya-*` prefix); never remove `barista-*` rules.

## Reference
- [references/layouts-and-rules.md](references/layouts-and-rules.md)
