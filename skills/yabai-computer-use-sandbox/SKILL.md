---
name: yabai-computer-use-sandbox
description: Use for isolated macOS GUI testing and background computer-use automation with yaya (Yet Another Yabai): leasing empty Spaces with UUID verification, OS-shell anti-collision guard (Launchpad/Mission Control/Spotlight), pre-launch exact-app rules, offscreen CGWindowID capture, AX actions, click-through HUD indicators, signal wait-for, assert-changed watchdog, and zero-spill cleanup.
---

# Yabai Computer-Use Sandbox (`yaya`)

## Lifecycle
1. **Check live Spaces & OS shell** (`yaya --compact scene` or `yaya_observe(mode="scene")`). Never ask the user to add a desktop.
2. **Acquire a lease** (defers if Launchpad/Mission Control/Spotlight is active; reuses empty hidden unlocked Space or creates one with UUID verification):
   `LEASE=$(yaya sandbox acquire --owner <name> --layout float | jq -r .lease_id)`
   Active leases automatically light up Barista's `agent_sandbox` pill (Peek / Reap) and flash a click-through HUD banner.
3. **Launch with pre-launch exact-app rule** (`open -g -a`, background, no focus steal):
   `yaya sandbox launch --lease "$LEASE" --app "<ExactAppName>" --grid 10:10:1:1:8:8`
4. **Drive cheaply in the background**:
   - Observe: `yaya_observe(mode="capture", target=<wid>, max_width=1280)` or `yaya_observe(mode="ax_tree", target=<wid>, query=...)`.
   - Act: `yaya_act(action="ax_action", ...)` first; fall back to `cursor-computer-use` (`{"scope":"app","pid":...}`). Never call `computer_start_control` unless asked.
   - Wait without polling: `yaya_act(action="wait_for", event="dialog|title-change|window-created", app_regex=...)`.
   - Catch stuck clicks immediately: `yaya_act(action="assert_changed", target=<wid>, before_path=...)`.
5. **Always clean up (zero-spill)**:
   `yaya sandbox release "$LEASE" --close-windows --destroy-space` (or `yaya sandbox gc`). Never destroys a Space while windows remain on it.

## Reference
- [references/sandbox-lifecycle.md](references/sandbox-lifecycle.md)
