#!/usr/bin/env python3
"""yaya MCP Server — slim 4-tool stdio MCP wrapper (<5 KB schema).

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


def _props(spec: str, enums: dict[str, list[str]] | None = None) -> dict[str, Any]:
    types = {"s": "string", "b": "boolean", "i": "integer", "n": "number"}
    out: dict[str, Any] = {}
    for group in spec.split():
        kind, names = group.split(":")
        for name in names.split(","):
            entry: dict[str, Any] = {"type": types[kind]}
            if enums and name in enums:
                entry["enum"] = enums[name]
            out[name] = entry
    return out


TOOLS: list[dict[str, Any]] = [
    {
        "name": "yaya_observe",
        "description": "Inspect scene/window/toolkit/config/audit, dump AX tree, capture window (SCK/legacy), or run Vision+AX Set-of-Mark.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": _props(
                "s:mode,target,query,out_path,diff_against,backend,ocr,roi i:space,max_nodes,max_width,max_depth b:interactive_only,prime_ax,no_ax,verbose",
                {
                    "mode": ["scene", "window", "doctor", "os_state", "config", "toolkit", "ax_tree", "capture", "som", "audit_tail"],
                    "backend": ["auto", "sck", "legacy"],
                    "ocr": ["fast", "accurate"],
                },
            ),
            "required": ["mode"],
        },
    },
    {
        "name": "yaya_sandbox",
        "description": "Manage isolated agent Space leases and optional experimental virtual display holders.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                **_props(
                    "s:action,owner,lease_id,app,title_regex,layout,label,grid,manage,sub_layer i:display,ttl_sec,width,height n:wait_sec b:one_shot,close_windows,destroy_space,dry_run,create_if_needed",
                    {
                        "action": ["acquire", "launch", "release", "list", "gc", "reap_all", "vdisplay_start", "vdisplay_status", "vdisplay_stop"],
                        "layout": ["float", "bsp", "stack"],
                        "manage": ["on", "off"],
                        "sub_layer": ["below", "normal", "above"],
                    },
                ),
                "command": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["action"],
        },
    },
    {
        "name": "yaya_layout",
        "description": "Arrange windows, apply/undo workflow profiles, tune yabai config, clean spaces, or manage UUID snapshots.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                **_props(
                    "s:action,preset,name,value,lease_id,corner i:space n:ratio,width_frac,height_frac b:allow_occupied,dry_run,verbose",
                    {
                        "action": [
                            "arrange", "profile_list", "profile_apply", "profile_undo",
                            "snapshot_save", "snapshot_diff", "snapshot_restore",
                            "config_set", "config_tune", "space_clean",
                        ],
                        "corner": ["top-left", "top-right", "bottom-left", "bottom-right"],
                    },
                ),
                "window_ids": {"type": "array", "items": {"type": "integer"}},
                "apps": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["action"],
        },
    },
    {
        "name": "yaya_act",
        "description": "Policy-gated AX/tiered input (with closed-loop verify), macros, signal wait, HUD, and window/Space control.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": _props(
                "s:action,target,label,hud_mode,color,role,title_regex,identifier,ax_op,op,tier,value,before_path,roi,expect,event,app_regex,snapshot,find,flags,key_name,name,review_sha256 i:wait_ms,window_id,index,keycode,mark,dx,dy,steps n:duration,min_delta_pct,timeout_sec,x,y,to_x,to_y b:prime_ax,foreground,confirm_destructive,verify,dry_run,stop",
                {
                    "action": [
                        "ax_action", "input", "assert_changed", "wait_for", "hud",
                        "win_focus", "win_summon", "win_scratchpad", "space_switch",
                        "macro_record", "macro_list", "macro_replay",
                    ],
                    "hud_mode": ["banner", "border"],
                    "color": ["peach", "green", "blue", "red"],
                    "tier": ["auto", "ax", "window", "focusAssisted", "global"],
                    "op": ["press", "showMenu", "setValue", "replaceSelection", "focus", "click", "doubleClick", "rightClick", "drag", "scroll", "key", "type"],
                    "event": ["window-created", "title-change", "dialog", "window-destroyed"],
                },
            ),
            "required": ["action"],
        },
    },
]


def _req(args: dict[str, Any], key: str) -> Any:
    if key not in args or args[key] is None:
        raise ValueError(f"missing required argument: {key}")
    return args[key]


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
        mode = str(_req(args, "mode"))
        if mode == "scene":
            raw = wm.build_scene(space_filter=args.get("space"))
            return raw if verbose else compact_scene(raw)
        if mode == "window":
            raw = wm.inspect_window(str(_req(args, "target")))
            return raw if verbose else raw["computer_use_target"]
        if mode == "doctor":
            return wm.doctor()
        if mode == "os_state":
            return wm.os_state()
        if mode == "config":
            return wm.config_get_all(key=args.get("target"))
        if mode == "toolkit":
            return wm.toolkit_info(str(_req(args, "target")))
        if mode == "ax_tree":
            return wm.ax_tree(
                target=str(_req(args, "target")),
                interactive_only=bool(args.get("interactive_only", True)),
                max_depth=int(args.get("max_depth", 5)),
                max_nodes=int(args.get("max_nodes", 80)),
                query=args.get("query"),
                compact=not verbose,
                prime_ax=bool(args.get("prime_ax", False)),
            )
        if mode == "capture":
            return wm.capture_window(
                target=str(_req(args, "target")),
                out_path=args.get("out_path"),
                max_width=args.get("max_width"),
                diff_against=args.get("diff_against"),
                backend=str(args.get("backend", "auto")),
                roi=args.get("roi"),
            )
        if mode == "som":
            return wm.som(
                target=str(_req(args, "target")),
                out_path=args.get("out_path"),
                ocr=str(args.get("ocr", "fast")),
                prime_ax=bool(args.get("prime_ax", False)),
                no_ax=bool(args.get("no_ax", False)),
                query=args.get("query"),
                backend=str(args.get("backend", "auto")),
                max_width=args.get("max_width"),
            )
        if mode == "audit_tail":
            return wm.audit_tail(n=int(args.get("max_nodes", 20)))
        raise ValueError(f"unsupported observe mode: {mode}")

    if name == "yaya_sandbox":
        action = str(_req(args, "action"))
        if action == "acquire":
            return wm.sandbox_acquire(
                owner=str(_req(args, "owner")),
                display=args.get("display"),
                layout=str(args.get("layout", "float")),
                label=args.get("label"),
                ttl_sec=int(args.get("ttl_sec", 3600)),
                create_if_needed=bool(args.get("create_if_needed", True)),
            )
        if action == "launch":
            return wm.sandbox_launch(
                lease_id=str(_req(args, "lease_id")),
                app=str(_req(args, "app")),
                title_regex=args.get("title_regex"),
                manage=str(args.get("manage", "off")),
                sub_layer=str(args.get("sub_layer", "below")),
                grid=args.get("grid"),
                wait_sec=float(args.get("wait_sec", 10.0)),
                one_shot=bool(args.get("one_shot", False)),
                command=args.get("command"),
            )
        if action == "release":
            return wm.sandbox_release(
                lease_id=str(_req(args, "lease_id")),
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
        if action == "vdisplay_start":
            return wm.vdisplay_start(
                lease_id=str(_req(args, "lease_id")),
                width=int(args.get("width", 1280)),
                height=int(args.get("height", 720)),
            )
        if action == "vdisplay_status":
            return wm.vdisplay_status(lease_id=args.get("lease_id"))
        if action == "vdisplay_stop":
            return wm.vdisplay_stop(lease_id=str(_req(args, "lease_id")))
        raise ValueError(f"unsupported sandbox action: {action}")

    if name == "yaya_layout":
        action = str(_req(args, "action"))
        if action == "arrange":
            res = wm.arrange(
                preset=str(_req(args, "preset")),
                space=args.get("space"),
                lease_id=args.get("lease_id"),
                window_ids=args.get("window_ids"),
                apps=args.get("apps"),
                ratio=float(args.get("ratio", 0.5)),
                width_frac=float(args.get("width_frac", 0.75)),
                height_frac=float(args.get("height_frac", 0.80)),
                corner=str(args.get("corner", "bottom-right")),
                allow_occupied=bool(args.get("allow_occupied", False)),
                dry_run=bool(args.get("dry_run", False)),
            )
            return res if verbose else _compact_arrange(res)
        if action == "profile_list":
            return wm.store.list_profiles()
        if action == "profile_apply":
            res = wm.profile_apply(
                name=str(_req(args, "name")),
                space=args.get("space"),
                dry_run=bool(args.get("dry_run", False)),
            )
            if not verbose and isinstance(res.get("arranged"), dict):
                res = {**res, "arranged": _compact_arrange(res["arranged"])}
            return res
        if action == "profile_undo":
            res = wm.profile_undo(name=str(_req(args, "name")), dry_run=bool(args.get("dry_run", False)))
            return res if verbose else _compact_restore(res)
        if action == "snapshot_save":
            return wm.snapshot_save(str(_req(args, "name")), space_filter=args.get("space"))
        if action == "snapshot_diff":
            return wm.snapshot_diff(str(_req(args, "name")))
        if action == "snapshot_restore":
            res = wm.snapshot_restore(str(_req(args, "name")), dry_run=bool(args.get("dry_run", False)))
            return res if verbose else _compact_restore(res)
        if action == "config_set":
            return wm.config_set(str(_req(args, "name")), str(_req(args, "value")), space=args.get("space"))
        if action == "config_tune":
            return wm.config_tune(str(_req(args, "preset")), dry_run=bool(args.get("dry_run", False)))
        if action == "space_clean":
            return wm.space_clean(dry_run=bool(args.get("dry_run", False)))
        raise ValueError(f"unsupported layout action: {action}")

    if name == "yaya_act":
        action = str(_req(args, "action"))
        if action == "ax_action":
            return wm.ax_action(
                target=str(_req(args, "target")),
                role=args.get("role"),
                title_regex=args.get("title_regex"),
                identifier=args.get("identifier"),
                action=str(args.get("ax_op", "AXPress")),
                value=args.get("value"),
                index=int(args.get("index", 0)),
                prime_ax=bool(args.get("prime_ax", False)),
                confirm_destructive=bool(args.get("confirm_destructive", False)),
            )
        if action == "input":
            return wm.input_action(
                target=str(_req(args, "target")),
                op=str(_req(args, "op")),
                tier=str(args.get("tier", "auto")),
                role=args.get("role"),
                title_regex=args.get("title_regex"),
                identifier=args.get("identifier"),
                value=args.get("value"),
                index=args.get("index"),
                snapshot=args.get("snapshot"),
                mark=args.get("mark"),
                find=args.get("find"),
                x=args.get("x"),
                y=args.get("y"),
                to_x=args.get("to_x"),
                to_y=args.get("to_y"),
                steps=args.get("steps"),
                dx=args.get("dx"),
                dy=args.get("dy"),
                keycode=args.get("keycode"),
                key_name=args.get("key_name"),
                flags=args.get("flags"),
                foreground=bool(args.get("foreground", False)),
                confirm_destructive=bool(args.get("confirm_destructive", False)),
                prime_ax=bool(args.get("prime_ax", False)),
                verify=bool(args.get("verify", False)),
                wait_ms=int(args.get("wait_ms", 250)),
                expect=args.get("expect"),
            )
        if action == "assert_changed":
            return wm.assert_changed(
                target=str(_req(args, "target")),
                before_path=str(_req(args, "before_path")),
                wait_ms=int(args.get("wait_ms", 300)),
                min_delta_pct=float(args.get("min_delta_pct", 0.5)),
                roi=args.get("roi"),
                expect=args.get("expect"),
            )
        if action == "wait_for":
            return wm.wait_for(
                event=str(_req(args, "event")),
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
            return wm.win_focus(str(_req(args, "target")))
        if action == "win_summon":
            return wm.win_summon(str(_req(args, "target")), layout=args.get("label"))
        if action == "win_scratchpad":
            return wm.win_scratchpad(str(_req(args, "target")))
        if action == "space_switch":
            return wm.space_switch(str(_req(args, "target")))
        if action == "macro_record":
            return wm.macro_record(str(_req(args, "name")), target=args.get("target"), stop=bool(args.get("stop", False)))
        if action == "macro_list":
            return wm.macro_list()
        if action == "macro_replay":
            return wm.macro_replay(
                str(_req(args, "name")),
                target=str(_req(args, "target")),
                review_sha256=args.get("review_sha256"),
                dry_run=bool(args.get("dry_run", False)),
            )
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
                "serverInfo": {"name": "yaya-mcp", "version": "1.1.0"},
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
