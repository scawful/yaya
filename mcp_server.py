#!/usr/bin/env python3
"""yaya MCP Server — slim 4-tool stdio MCP wrapper for minimal context overhead.

Consolidates all capabilities into 4 action-routed tools (`yaya_observe`,
`yaya_sandbox`, `yaya_layout`, `yaya_act`) and emits compact JSON by default
(pass `verbose: true` when full raw fields are needed).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from yaya import YabaiError, YabaiWM, compact_scene


TOOLS: list[dict[str, Any]] = [
    {
        "name": "yaya_observe",
        "description": "Read-only macOS window/space inspection, yabai config read, offscreen CGWindowID capture, or AX tree dump.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["scene", "window", "doctor", "os_state", "config", "ax_tree", "capture"]},
                "target": {"type": "string", "description": "Window ID, app/title regex, or yabai config key."},
                "space": {"type": "integer", "description": "Filter space index (scene)."},
                "query": {"type": "string", "description": "Filter regex for AX nodes (ax_tree)."},
                "interactive_only": {"type": "boolean"},
                "max_nodes": {"type": "integer"},
                "max_width": {"type": "integer", "description": "Max image dimension px (capture)."},
                "out_path": {"type": "string"},
                "diff_against": {"type": "string"},
                "verbose": {"type": "boolean", "description": "Return full unpruned payload."},
            },
            "required": ["mode"],
        },
    },
    {
        "name": "yaya_sandbox",
        "description": "Manage isolated empty macOS Space leases for background computer-use runs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["acquire", "launch", "release", "list", "gc", "reap_all"]},
                "owner": {"type": "string"},
                "lease_id": {"type": "string"},
                "app": {"type": "string"},
                "title_regex": {"type": "string"},
                "display": {"type": "integer"},
                "layout": {"type": "string", "enum": ["float", "bsp", "stack"]},
                "label": {"type": "string"},
                "grid": {"type": "string"},
                "manage": {"type": "string", "enum": ["on", "off"]},
                "sub_layer": {"type": "string", "enum": ["below", "normal", "above"]},
                "command": {"type": "array", "items": {"type": "string"}},
                "one_shot": {"type": "boolean"},
                "close_windows": {"type": "boolean"},
                "destroy_space": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "yaya_layout",
        "description": "Arrange windows, apply/undo workflow profiles, tune yabai config, clean spaces, or manage UUID snapshots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "arrange", "profile_list", "profile_apply", "profile_undo",
                        "snapshot_save", "snapshot_diff", "snapshot_restore",
                        "config_set", "config_tune", "space_clean",
                    ],
                },
                "preset": {"type": "string", "description": "Layout preset or config tune preset (razor/airy/focus/presentation)."},
                "name": {"type": "string", "description": "Profile/snapshot name or yabai config key."},
                "value": {"type": "string", "description": "Value for config_set."},
                "space": {"type": "integer"},
                "lease_id": {"type": "string"},
                "window_ids": {"type": "array", "items": {"type": "integer"}},
                "apps": {"type": "array", "items": {"type": "string"}},
                "ratio": {"type": "number"},
                "width_frac": {"type": "number"},
                "height_frac": {"type": "number"},
                "corner": {"type": "string", "enum": ["top-left", "top-right", "bottom-left", "bottom-right"]},
                "allow_occupied": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
                "verbose": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "yaya_act",
        "description": "Background AX actions, visual delta watchdog, yabai signal wait, HUD indicator, or smart win/space actions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "ax_action", "assert_changed", "wait_for", "hud",
                        "win_focus", "win_summon", "win_scratchpad", "space_switch",
                    ],
                },
                "target": {"type": "string"},
                "label": {"type": "string"},
                "hud_mode": {"type": "string", "enum": ["banner", "border"]},
                "color": {"type": "string", "enum": ["peach", "green", "blue", "red"]},
                "duration": {"type": "number"},
                "role": {"type": "string"},
                "title_regex": {"type": "string"},
                "identifier": {"type": "string"},
                "ax_op": {"type": "string", "description": "AXPress, AXConfirm, focus, or set-value."},
                "value": {"type": "string"},
                "before_path": {"type": "string"},
                "wait_ms": {"type": "integer"},
                "min_delta_pct": {"type": "number"},
                "event": {"type": "string", "enum": ["window-created", "title-change", "dialog", "window-destroyed"]},
                "app_regex": {"type": "string"},
                "window_id": {"type": "integer"},
                "timeout_sec": {"type": "number"},
            },
            "required": ["action"],
        },
    },
]


def _compact_arrange(res: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"preset": res["preset"], "space": res["space"], "dry_run": res["dry_run"]}
    if res.get("dry_run"):
        out["plan"] = [{"id": p["window_id"], "app": p["app"], "frame": p["target_frame"]} for p in res.get("plan", [])]
    elif res.get("verified") is not None:
        out["placed"] = len(res["verified"])
        mismatches = [
            v for v in res["verified"]
            if v.get("actual") and any(abs(v["target"][k] - v["actual"][k]) > 4.0 for k in ("x", "y", "w", "h"))
        ]
        if mismatches:
            out["mismatches"] = mismatches
    elif res.get("commands"):
        out["commands"] = len(res["commands"])
    return out


def _compact_restore(res: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": res["name"],
        "dry_run": res["dry_run"],
        "planned": res["planned_commands"],
        "applied": res["applied"],
    }
    if res.get("skipped"):
        out["skipped"] = res["skipped"]
    if res.get("errors"):
        out["errors"] = res["errors"]
    return out


def dispatch_tool(wm: YabaiWM, name: str, args: dict[str, Any]) -> Any:
    verbose = bool(args.get("verbose", False))

    if name == "yaya_observe":
        mode = str(args.get("mode", ""))
        if mode == "scene":
            raw = wm.build_scene(space_filter=args.get("space"))
            return raw if verbose else compact_scene(raw)
        if mode == "window":
            raw = wm.inspect_window(str(args["target"]))
            return raw if verbose else raw["computer_use_target"]
        if mode == "doctor":
            return wm.doctor()
        if mode == "os_state":
            return wm.os_state()
        if mode == "config":
            return wm.config_get_all(key=args.get("target"))
        if mode == "ax_tree":
            return wm.ax_tree(
                target=str(args["target"]),
                interactive_only=bool(args.get("interactive_only", True)),
                max_depth=int(args.get("max_depth", 5)),
                max_nodes=int(args.get("max_nodes", 80)),
                query=args.get("query"),
                compact=not verbose,
            )
        if mode == "capture":
            return wm.capture_window(
                target=str(args["target"]),
                out_path=args.get("out_path"),
                max_width=args.get("max_width"),
                diff_against=args.get("diff_against"),
            )
        raise ValueError(f"unsupported observe mode: {mode}")

    if name == "yaya_sandbox":
        action = str(args.get("action", ""))
        if action == "acquire":
            return wm.sandbox_acquire(
                owner=str(args["owner"]),
                display=args.get("display"),
                layout=args.get("layout", "float"),
                label=args.get("label"),
                ttl_sec=int(args.get("ttl_sec", 3600)),
                create_if_needed=bool(args.get("create_if_needed", True)),
            )
        if action == "launch":
            return wm.sandbox_launch(
                lease_id=str(args["lease_id"]),
                app=str(args["app"]),
                title_regex=args.get("title_regex"),
                manage=args.get("manage", "off"),
                sub_layer=args.get("sub_layer", "below"),
                grid=args.get("grid"),
                wait_sec=float(args.get("wait_sec", 10.0)),
                one_shot=bool(args.get("one_shot", False)),
                command=args.get("command"),
            )
        if action == "release":
            return wm.sandbox_release(
                lease_id=str(args["lease_id"]),
                destroy_space=bool(args.get("destroy_space", False)),
                close_windows=bool(args.get("close_windows", False)),
                dry_run=bool(args.get("dry_run", False)),
            )
        if action == "list":
            return wm.sandbox_list()
        if action == "gc":
            return wm.sandbox_gc(dry_run=bool(args.get("dry_run", False)))
        if action == "reap_all":
            return wm.sandbox_reap_all(dry_run=bool(args.get("dry_run", False)))
        raise ValueError(f"unsupported sandbox action: {action}")

    if name == "yaya_layout":
        action = str(args.get("action", ""))
        if action == "arrange":
            res = wm.arrange(
                preset=str(args["preset"]),
                space=args.get("space"),
                lease_id=args.get("lease_id"),
                window_ids=args.get("window_ids"),
                apps=args.get("apps"),
                ratio=float(args.get("ratio", 0.5)),
                width_frac=float(args.get("width_frac", 0.75)),
                height_frac=float(args.get("height_frac", 0.80)),
                corner=args.get("corner", "bottom-right"),
                allow_occupied=bool(args.get("allow_occupied", False)),
                dry_run=bool(args.get("dry_run", False)),
            )
            return res if verbose else _compact_arrange(res)
        if action == "profile_list":
            return wm.store.list_profiles()
        if action == "profile_apply":
            res = wm.profile_apply(
                name=str(args["name"]),
                space=args.get("space"),
                dry_run=bool(args.get("dry_run", False)),
            )
            if not verbose and isinstance(res.get("arranged"), dict):
                res = {**res, "arranged": _compact_arrange(res["arranged"])}
            return res
        if action == "profile_undo":
            res = wm.profile_undo(name=str(args["name"]), dry_run=bool(args.get("dry_run", False)))
            return res if verbose else _compact_restore(res)
        if action == "snapshot_save":
            return wm.snapshot_save(str(args["name"]), space_filter=args.get("space"))
        if action == "snapshot_diff":
            return wm.snapshot_diff(str(args["name"]))
        if action == "snapshot_restore":
            res = wm.snapshot_restore(str(args["name"]), dry_run=bool(args.get("dry_run", False)))
            return res if verbose else _compact_restore(res)
        if action == "config_set":
            return wm.config_set(str(args["name"]), str(args["value"]), space=args.get("space"))
        if action == "config_tune":
            return wm.config_tune(str(args["preset"]), dry_run=bool(args.get("dry_run", False)))
        if action == "space_clean":
            return wm.space_clean(dry_run=bool(args.get("dry_run", False)))
        raise ValueError(f"unsupported layout action: {action}")

    if name == "yaya_act":
        action = str(args.get("action", ""))
        if action == "ax_action":
            return wm.ax_action(
                target=str(args["target"]),
                role=args.get("role"),
                title_regex=args.get("title_regex"),
                identifier=args.get("identifier"),
                action=str(args.get("ax_op", "AXPress")),
                value=args.get("value"),
                index=int(args.get("index", 0)),
            )
        if action == "assert_changed":
            return wm.assert_changed(
                target=str(args["target"]),
                before_path=str(args["before_path"]),
                wait_ms=int(args.get("wait_ms", 300)),
                min_delta_pct=float(args.get("min_delta_pct", 0.5)),
            )
        if action == "wait_for":
            return wm.wait_for(
                event=str(args["event"]),
                app_regex=args.get("app_regex"),
                title_regex=args.get("title_regex"),
                window_id=args.get("window_id"),
                timeout_sec=float(args.get("timeout_sec", 15.0)),
            )
        if action == "hud":
            return wm.flash_hud(
                label=str(args.get("label", "Agent active")),
                mode=str(args.get("hud_mode", "banner")),
                target=args.get("target"),
                color=str(args.get("color", "peach")),
                duration=float(args.get("duration", 1.4)),
            )
        if action == "win_focus":
            return wm.win_focus(str(args["target"]))
        if action == "win_summon":
            return wm.win_summon(str(args["target"]), layout=args.get("label"))
        if action == "win_scratchpad":
            return wm.win_scratchpad(str(args["target"]))
        if action == "space_switch":
            return wm.space_switch(str(args["target"]))
        raise ValueError(f"unsupported act action: {action}")

    raise KeyError(f"Unknown tool: {name}")


def _write_message(payload: dict[str, Any], framed: bool) -> None:
    encoded = json.dumps(payload, separators=(",", ":"))
    if framed:
        sys.stdout.write(f"Content-Length: {len(encoded.encode('utf-8'))}\r\n\r\n{encoded}")
    else:
        sys.stdout.write(encoded + "\n")
    sys.stdout.flush()


def _read_message() -> tuple[dict[str, Any] | None, bool]:
    """Read either newline-delimited JSON-RPC or Content-Length framed JSON-RPC."""
    while True:
        line = sys.stdin.readline()
        if not line:
            return None, False
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("{"):
            return json.loads(stripped), False
        headers: dict[str, str] = {}
        while True:
            if ":" in stripped:
                k, v = stripped.split(":", 1)
                headers[k.strip().lower()] = v.strip()
            nxt = sys.stdin.readline()
            if not nxt or not nxt.strip():
                break
            stripped = nxt.strip()
        length = int(headers.get("content-length", "0"))
        if length <= 0:
            return None, True
        body = sys.stdin.read(length)
        return json.loads(body), True


def handle_request(wm: YabaiWM, msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method", "")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "yaya-mcp", "version": "1.0.0"},
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        try:
            result = dispatch_tool(wm, tool_name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, separators=(",", ":"))}],
                },
            }
        except KeyError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": str(exc)},
            }
        except (YabaiError, ValueError, TypeError) as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, separators=(",", ":"))}],
                },
            }
    if req_id is not None:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    return None


def main() -> int:
    wm = YabaiWM()
    while True:
        msg, framed = _read_message()
        if msg is None:
            break
        resp = handle_request(wm, msg)
        if resp is not None:
            _write_message(resp, framed=framed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
