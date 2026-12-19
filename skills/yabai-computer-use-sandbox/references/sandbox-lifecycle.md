# Sandbox Lifecycle & Troubleshooting

## Eligibility Rules for Reusing an Existing Space
A Space is `eligible_for_sandbox` only when all five hold:
1. `window_count == 0`
2. `is-visible == false` (not currently displayed on any monitor)
3. `is-native-fullscreen == false`
4. Not listed in Barista's `~/.config/sketchybar/state.json` `spaces.locked_spaces`
5. Not already held by an active lease in `~/.local/state/yabai-agent/leases.json`

## When `space --create` Exits 0 Without Creating a Space
yabai can occasionally exit 0 without creating a new Space UUID (typically when Dock restarted and the scripting addition wasn't reloaded).
- `yabai-wm sandbox acquire` diffs Space UUIDs before and after `space --create` and fails loudly if no new UUID appeared.
- Recovery: run `sudo -n /opt/homebrew/bin/yabai --load-sa` (configured NOPASSWD in sudoers on this Mac) and retry `yabai-wm sandbox acquire`.

## Pairing with `cursor-computer-use`
1. `yabai-wm sandbox launch` returns:
   ```json
   "computer_use_target": {
     "scope": "app",
     "pid": 12345,
     "app": "Safari",
     "window_id": 67890,
     "space": 4
   }
   ```
2. Use `computer_resolve_app` or `computer_apps` to get `target_id` for that `pid`, then run `computer_screenshot`, `computer_app_state`, `computer_click`, `computer_type` with `{"scope": "app", "pid": ..., "target_id": ...}`.
3. If `yabai-wm inspect-window <window_id>` shows `occluded_pct >= 50%` inside the sandbox, run `yabai-wm arrange side-by-side --lease "$LEASE"` or `yabai-wm arrange center --lease "$LEASE" --windows <id>` to unmask it before interacting.
