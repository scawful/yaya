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
4. **Drive cheaply & safely in the background**:
   - Observe & Ground: `yaya_observe(mode="toolkit", target=<wid>)`, `yaya_observe(mode="capture", target=<wid>, backend="auto")`, `yaya_observe(mode="ax_tree", target=<wid>, prime_ax=True, query=...)`, or `yaya_observe(mode="som", target=<wid>, ocr="fast")` (Vision OCR + AX Set-of-Mark).
   - Act (policy-gated & audited): `yaya_act(action="input", target=<wid>, op="press|click|key", ...)` (supports `--snapshot`/`--mark` from `som` and `ax`/`window`/`focusAssisted` tiers); fall back to `cursor-computer-use` (`{"scope":"app","pid":...}`). Never call `computer_start_control` unless asked.
   - For pointer input use `find` with `op="click"`. For AX `press` use `role`, `title_regex` or `identifier`. Check the actual resulting UI and `verified`.
   - Wait without polling: `yaya_act(action="wait_for", event="dialog|title-change|window-created", app_regex=...)`.
   - Tri-signal verification: `yaya_act(action="assert_changed", target=<wid>, before_path=..., roi="norm:x,y,w,h")`.
   - Zero-VLM repeat runs: `yaya macro record|list|replay` (requires human-reviewed `--review-sha256`).
   - Safety: `~/.config/yaya/policy.json` (`yaya init-policy`) blocks sensitive apps & gates destructive titles; every action logs to `~/.local/state/yaya/audit.jsonl`.
5. **Always clean up (zero-spill)**:
   `yaya sandbox release "$LEASE" --close-windows --destroy-space` (or `yaya sandbox gc`). Inspect `cleanup_pending` for preserved windows. Check `doctor.policy.allow_space_create_destroy`. When false, reuse existing hidden Spaces only. If none is available, defer the run. Avoid direct yabai creation or destruction. On older servers use `--no-create` (MCP `create_if_needed=false`) and omit `--destroy-space`.

## Reference
- [references/sandbox-lifecycle.md](references/sandbox-lifecycle.md)
