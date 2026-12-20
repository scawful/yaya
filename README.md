# yaya — Yet Another Yabai

**Intelligent macOS window management, isolated agent Spaces, and focus-free computer-use infrastructure built on top of `yabai` + native macOS APIs.**

Zero Python dependencies (stdlib Python 3.10+) + a single-file native Swift helper (`yaya-ax`) + a slim **4-tool** stdio MCP server designed so it doesn't bloat agent context.

---

## Why `yaya`?

Agents driving macOS GUIs usually burn tokens on full-screen screenshots, hijack the user's active Space, collide with Mission Control / Launchpad transitions, and leave stray windows or yabai rules behind. `yaya` wraps `yabai` and macOS Quartz/Accessibility APIs into a safe, human-first layer:

- **Compact Scene & 2D Occlusion Graph (`yaya scene`, `yaya --compact scene`)**: Subtracts `external_bar` insets & paddings, computes exact sweep-line 2D overlap (`sub-layer` aware), respects Barista locked Spaces, and emits `computer_use_ready` + `cu_block_reasons`.
- **Isolated Agent Space Leases (`yaya sandbox acquire|launch|release|list|gc|reap-all`)**:
  - Reuses an eligible empty, hidden, unlocked, unleased Space — or creates one via `yabai -m space --create` with **UUID verification**.
  - Installs a scoped `yaya-*` exact-app rule *before* launching in background (`open -g -a`).
  - Cleanup checks window ID, PID and app before closing owned windows. Unrecognized windows stay open and can leave cleanup pending.
- **Anti-Collision OS Shell Guard (`yaya os-state`)**: Detects **Launchpad**, **Mission Control**, **Spotlight / Raycast / Alfred**, **Screen Lock**, and human HID idle time via CoreGraphics — automatically deferring space mutations while the user is in a system transition.
- **Visible Computer-Use Indicators (`yaya hud` + Barista Pill)**:
  - Non-activating, click-through AppKit HUD (`--mode banner` or glowing `--mode border --target <wid>`) that never steals focus or enters `Cmd+Tab`.
  - Event-driven SketchyBar/Barista trigger (`agent_sandbox_update`) with zero polling.
- **ScreenCaptureKit Capture (`yaya capture --backend auto|sck|legacy`) & Tri-Signal Watchdog (`yaya assert-changed --roi ...`)**: Captures single windows shadow-free at 2× Retina via `SCScreenshotManager` (with cross-process `capture.lock` and automatic `screencapture -l` fallback), computes ROI + full-frame pixel delta, performs semantic AX tree diffs, and detects newly spawned modals/sheets (`AXDialog`, `AXSheet`).
- **Hybrid Grounding (`yaya som`) & Scoped Electron/Chromium AX Priming (`--prime-ax`)**: Fuses live AX interactive elements with Apple `Vision.framework` (`VNRecognizeTextRequest`) OCR in logical window points, prunes duplicate AX/OCR boxes, places non-overlapping `[1]`..`[N]` Set-of-Mark badges, supports `--query <regex>` and pure-OCR `--no-ax` fast mode, and persists snapshot manifests for staleness-checked targeting.
- **Toolkit Detection (`yaya toolkit`) & Closed-Loop 4-Tier Background Input (`yaya input --find ... --verify`)**: Classifies `native`, `electron`, `chromium`, `sdl_imgui`, `qt`, and `java` windows (including unbundled binaries via Mach-O header sniffing); routes `click`, `doubleClick`, `rightClick`, `drag` (`--to-x`, `--to-y`, `--steps`), `scroll`, `key` (named keys like `return`, `tab`, `f1`..`f12`), `type` (Unicode text, never logged to audit), and AX ops across `ax`, `window` (`CGEventPostToPid` + field 51 + dynamically resolved `CGEventSetWindowLocation`), `focusAssisted`, and explicit policy-gated `global`. Passing `--find <regex>` grounds via SoM with strict ambiguity checking and `--verify` executes a full closed-loop cycle (pre-action baseline + auto-derived ROI + tri-signal visual/AX/dialog verification) in a single call.
- **Policy Guard, Audit Journal, Storage GC, & Deterministic Macros (`yaya init-policy`, `yaya audit tail`, `yaya sandbox gc`, `yaya macro`)**: `~/.config/yaya/policy.json` blocks sensitive apps/secure fields and gates destructive labels (`--confirm-destructive`); `~/.local/state/yaya/audit.jsonl` records structured intents/results (inspect via `yaya audit tail`); `yaya doctor` reports live TCC preflight (`accessibility`, `screen_capture`, `post_event`), policy posture, and disk usage while `yaya sandbox gc` prunes stale captures/SoM manifests; `yaya macro record|list|replay` replays SHA-256 reviewed workflows with zero VLM tokens.
- **Live Mini-MacArena Evaluation Harness (`make eval`)**: Benchmarks real `ScreenCaptureKit` capture latency/scale, `Vision.framework` SoM OCR coordinate error against a non-activating AppKit test receiver (`evals/test_receiver.swift`), ROI pixel-diff isolation, Mach-O toolkit detection, MCP 4-tool schema byte budget (<5 KB), and fail-closed TCC input behavior.
- **Optional Experimental Virtual Display (`yaya sandbox vdisplay-status|start|stop`)**: Runtime-probed `CGVirtualDisplay` holder gated behind `allow_virtual_display` in `policy.json`.
- **Event-Driven Signals (`yaya wait-for`)**: Auto-cleaned `yabai -m signal` waits for `window-created`, `title-change`, `dialog`, and `window-destroyed`.
- **Semantic Accessibility Tree & Background Actions (`yaya ax-tree`, `yaya ax-action`)**: Native Swift AX walker with dynamically loaded `_AXUIElementGetWindow`, strict window resolution, `--prime-ax`, regex `--query` filtering, and background `AXPress` / `focus` / `set-value`.
- **Declarative Layouts (`yaya arrange`), Named Workflow Profiles (`yaya profile`), & UUID Snapshots (`yaya snapshot`)**: Presets (`side-by-side`, `focus-and-stack`, `tri-pane`, `grid`, `center`, `pip`, `tile-bsp`), built-in profiles (`oracle-dev`, `review-swarm`, `studio`) with automatic pre-apply undo snapshots, and Mission Control reorder-safe rollback.
- **Yabai Config, Smart Window/Space Controls, & Multi-Harness Wiring (`yaya config`, `yaya win`, `yaya space`, `yaya wire`)**:
  - `yaya init-config` creates `~/.config/yaya/config.json` for HUD, OS guard, and scratchpad defaults.
  - `yaya config get|set|tune|export` inspects/modifies live yabai settings and applies ergonomic tuning presets (`razor`, `airy`, `focus`, `presentation`).
  - `yaya win focus|summon|scratchpad|swap|nudge` and `yaya space switch|clean` provide fast, OS-guarded window/Space control (ideal for `skhd` leader shortcuts).
  - `yaya wire --targets cursor,claude,codex` idempotently registers the slim 4-tool MCP server across harnesses with automatic `.bak-yaya` backups.
- **Slim 4-Tool MCP Server (`mcp_server.py`)**: Consolidates all capabilities into `yaya_observe`, `yaya_sandbox`, `yaya_layout`, and `yaya_act` (<5 KB total schema, compact JSON by default).

---

## Install

Requires macOS with `yabai` (v7+, scripting addition recommended for Space create/destroy) and Xcode Command Line Tools (`swiftc`).

```bash
git clone https://github.com/scawful/yaya.git
cd yaya
make install   # builds bin/yaya-ax and symlinks yaya + yaya-ax into ~/bin
make test      # 32 unit tests (offline mocks)
make eval      # accepts explicit permission rejection when PostEvent is unavailable
make eval-live # requires actual receiver events and stable desktop samples
```

## Background qualification

Run `make eval-live` with a stable foreground window. The receiver checks click and
double-click positions, four drag samples and the endpoint, typed Unicode events,
a modified key and scrolling. It compares the foreground PID, focused window ID
and cursor before and after each operation. Moving the mouse during a check can
invalidate the run. Keyboard receipt is measured in a process-local AppKit event
monitor, before first-responder handling. Confirm application behavior separately.

Use `--find` with pointer operations such as `--op click`. AX operations such as
`--op press` use `--role`, `--title` and `--identifier`. A posted event still needs
a verified outcome. Inspect `verified` and the expected UI state.

Space reservations are serialized across processes sharing a state directory.
Use `--no-create` when the Dock scripting addition is unavailable or unreliable.
Launch a direct executable when possible. Cleanup matches window ID, PID and app,
preserves unknown windows, and retains the lease when requested cleanup is
incomplete. Inspect `cleanup_pending` or the pending list before retrying.
Use `sandbox release` without `--destroy-space` to keep a test desktop for reuse.

### Reuse existing desktops on hosts with unreliable Dock scripting

Set `"allow_space_create_destroy": false` in the policy file shown by
`yaya doctor`. The default is `true` for compatibility. This applies to Yaya's
CLI, MCP, and Barista actions that call Yaya. It does not affect direct yabai
commands. Existing MCP servers running older code must reconnect to pick up
the new implementation. Check `yaya_observe(mode="doctor")` for the flag.

- Acquire still leases an eligible hidden Space. If none exists, it returns
  `space_creation_disabled_by_policy` even when MCP requests creation.
- Release, GC and Reap All preserve desktops, including those created before
  the policy changed. They can still remove rules and release leases.
  Inspect the returned actions for `space_destruction_disabled_by_policy`.
- `yaya space clean` returns an empty list without contacting yabai.
- Expired leases reserve their desktops until released or collected.

## Quick Start

```bash
# Health, OS shell state (Launchpad/Mission Control/idle), and compact scene
yaya doctor
yaya os-state
yaya --compact scene

# Isolated computer-use sandbox
LEASE=$(yaya sandbox acquire --owner browser-qa --layout float | jq -r .lease_id)
yaya sandbox launch --lease "$LEASE" --app "Safari" --grid 10:10:1:1:8:8
yaya capture "Safari" --max-width 1280 --out /tmp/before.png
yaya --compact ax-tree "Safari" --interactive-only --query "Reload|Search"
yaya ax-action "Safari" --role AXButton --title "Reload" --action AXPress
yaya assert-changed "Safari" --before /tmp/before.png --wait-ms 400
yaya sandbox release "$LEASE" --close-windows --destroy-space

# Visual indicator banner / target border (click-through, zero focus steal)
yaya hud "Agent active on sp#4" --color peach --duration 1.5

# Named workflow profiles with instant rollback
yaya profile list
yaya profile apply review-swarm --dry-run
yaya profile undo review-swarm

# Live yabai config inspection, ergonomic tuning, smart window/space ops
yaya init-config
yaya config get
yaya config tune airy --dry-run
yaya win scratchpad Ghostty
yaya space switch work
yaya space clean --dry-run

# Auto-wire slim 4-tool MCP server into Cursor, Claude, and Codex (with backups)
yaya wire --targets cursor,claude,codex
```

## MCP Registration (Cursor / Claude / Codex)

```json
{
  "mcpServers": {
    "yaya": {
      "command": "/opt/homebrew/bin/python3",
      "args": ["/path/to/yaya/mcp_server.py"]
    }
  }
}
```

## License

MIT — see [LICENSE](LICENSE).
