"""Unit tests for yabai_wm and mcp_server using a deterministic mock YabaiRunner."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_server import TOOLS, handle_request
from yaya import (
    AGENT_RULE_PREFIX,
    AGENT_SIGNAL_PREFIX,
    DEFAULT_POLICY,
    Rect,
    StateStore,
    YabaiError,
    YabaiWM,
    authorize_action,
    compute_union_area,
    diff_ax_trees,
    parse_external_bar,
)


class MockYabaiRunner:
    """In-memory mock of yabai -m queries, rules, signals, and mutations."""

    def __init__(self, displays=None, spaces=None, windows=None, rules=None, config=None):
        self.displays = displays or [
            {"index": 1, "id": 1, "uuid": "DISP-1", "frame": {"x": 0.0, "y": 0.0, "w": 1500.0, "h": 1000.0}, "spaces": [1, 2, 3]}
        ]
        self.spaces = spaces or [
            {"index": 1, "id": 101, "uuid": "SP-1", "label": "work", "display": 1, "type": "float", "is-visible": True, "has-focus": True, "is-native-fullscreen": False},
            {"index": 2, "id": 102, "uuid": "SP-2", "label": "", "display": 1, "type": "float", "is-visible": False, "has-focus": False, "is-native-fullscreen": False},
            {"index": 3, "id": 103, "uuid": "SP-3", "label": "", "display": 1, "type": "float", "is-visible": False, "has-focus": False, "is-native-fullscreen": False},
        ]
        self.windows = windows if windows is not None else [
            {"id": 10, "pid": 500, "app": "Cursor", "title": "Editor", "space": 1, "display": 1, "frame": {"x": 0.0, "y": 28.0, "w": 1000.0, "h": 900.0}, "is-visible": True, "has-focus": True, "is-floating": True, "is-minimized": False, "is-hidden": False, "is-sticky": False, "sub-layer": "below", "subrole": "AXStandardWindow"},
            {"id": 11, "pid": 501, "app": "Terminal", "title": "zsh", "space": 1, "display": 1, "frame": {"x": 500.0, "y": 28.0, "w": 1000.0, "h": 900.0}, "is-visible": True, "has-focus": False, "is-floating": True, "is-minimized": False, "is-hidden": False, "is-sticky": False, "sub-layer": "below", "subrole": "AXStandardWindow"},
            {"id": 20, "pid": 600, "app": "Safari", "title": "Docs", "space": 2, "display": 1, "frame": {"x": 10.0, "y": 30.0, "w": 800.0, "h": 700.0}, "is-visible": False, "has-focus": False, "is-floating": True, "is-minimized": False, "is-hidden": False, "is-sticky": False, "sub-layer": "below", "subrole": "AXStandardWindow"},
        ]
        self.rules = rules if rules is not None else [
            {"index": 0, "label": "barista-level-base", "app": ".*", "sub-layer": "below"}
        ]
        self.signals: list[dict[str, str]] = []
        self.config = config or {
            "external_bar": "all:28:0",
            "top_padding": "2",
            "bottom_padding": "2",
            "left_padding": "2",
            "right_padding": "2",
            "window_gap": "4",
        }
        self.binary = "/opt/homebrew/bin/yabai"
        self.commands: list[tuple[str, ...]] = []
        self.create_space_noop = False
        self._next_space_id = 200
        self.on_signal_added = None

    def version(self) -> str:
        return "yabai-v7.1.18"

    def config_get(self, key: str, default: str = "") -> str:
        return self.config.get(key, default)

    def run(self, *args: str, timeout=None) -> str:
        self.commands.append(args)
        if args[:2] == ("query", "--displays"):
            return json.dumps(self.displays)
        if args[:2] == ("query", "--spaces"):
            return json.dumps(self.spaces)
        if args[:2] == ("query", "--windows"):
            if len(args) == 4 and args[2] == "--window":
                wid = int(args[3])
                match = next((w for w in self.windows if w["id"] == wid), None)
                return json.dumps(match or {})
            return json.dumps(self.windows)
        if args[:2] == ("rule", "--list"):
            return json.dumps(self.rules)
        if args[:2] == ("rule", "--add"):
            rec = {}
            for kv in args[2:]:
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    rec[k] = v
            self.rules.append(rec)
            return ""
        if args[:2] == ("rule", "--remove"):
            lbl = args[2]
            self.rules = [r for r in self.rules if r.get("label") != lbl]
            return ""
        if args[:2] == ("signal", "--add"):
            rec = {}
            for kv in args[2:]:
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    rec[k] = v
            self.signals.append(rec)
            if self.on_signal_added:
                self.on_signal_added(rec)
            return ""
        if args[:2] == ("signal", "--remove"):
            lbl = args[2]
            self.signals = [s for s in self.signals if s.get("label") != lbl]
            return ""
        if args[:2] == ("signal", "--list"):
            return json.dumps(self.signals)
        if args[0] == "config":
            if len(args) == 3:
                self.config[args[1]] = args[2]
            elif len(args) == 5 and args[1] == "--space":
                self.config[f"space:{args[2]}:{args[3]}"] = args[4]
            return ""
        if args[:2] == ("space", "--focus"):
            target = args[2]
            if target.isdecimal():
                idx = int(target)
                for s in self.spaces:
                    s["has-focus"] = s["index"] == idx
                    s["is-visible"] = s["index"] == idx
            return ""
        if args[:2] == ("space", "--create"):
            if not self.create_space_noop:
                new_idx = len(self.spaces) + 1
                self._next_space_id += 1
                self.spaces.append({
                    "index": new_idx,
                    "id": self._next_space_id,
                    "uuid": f"SP-NEW-{new_idx}",
                    "label": "",
                    "display": 1,
                    "type": "float",
                    "is-visible": False,
                    "has-focus": False,
                    "is-native-fullscreen": False,
                })
            return ""
        if len(args) == 3 and args[0] == "space" and args[2] == "--destroy":
            idx = int(args[1])
            self.spaces = [s for s in self.spaces if s["index"] != idx]
            return ""
        if len(args) == 4 and args[0] == "space" and args[2] == "--layout":
            idx = int(args[1])
            for s in self.spaces:
                if s["index"] == idx:
                    s["type"] = args[3]
            return ""
        if len(args) == 4 and args[0] == "space" and args[2] == "--label":
            idx = int(args[1])
            for s in self.spaces:
                if s["index"] == idx:
                    s["label"] = args[3]
            return ""
        if args[0] == "window" and len(args) >= 3 and args[1].isdecimal():
            wid = int(args[1])
            win = next((w for w in self.windows if w["id"] == wid), None)
            if win:
                if args[2] == "--move" and args[3].startswith("abs:"):
                    _, x, y = args[3].split(":")
                    win["frame"]["x"] = float(x)
                    win["frame"]["y"] = float(y)
                elif args[2] == "--move" and args[3].startswith("rel:"):
                    _, dx, dy = args[3].split(":")
                    win["frame"]["x"] += float(dx)
                    win["frame"]["y"] += float(dy)
                elif args[2] == "--resize" and args[3].startswith("abs:"):
                    _, w, h = args[3].split(":")
                    win["frame"]["w"] = float(w)
                    win["frame"]["h"] = float(h)
                elif args[2] == "--toggle" and args[3] == "float":
                    win["is-floating"] = not win["is-floating"]
                elif args[2] == "--sub-layer":
                    win["sub-layer"] = args[3]
                elif args[2] == "--space":
                    win["space"] = int(args[3])
                elif args[2] == "--minimize":
                    win["is-minimized"] = True
                    win["has-focus"] = False
                elif args[2] == "--deminimize":
                    win["is-minimized"] = False
                elif args[2] == "--focus":
                    for other in self.windows:
                        other["has-focus"] = other["id"] == wid
                elif args[2] == "--close":
                    self.windows = [w for w in self.windows if w["id"] != wid]
            return ""
        return ""

    def query(self, *args: str, timeout=None):
        raw = self.run(*args, timeout=timeout).strip()
        return json.loads(raw) if raw else None


def make_wm(tmp_path: Path, runner: MockYabaiRunner | None = None, locked_spaces=None, ax_bin: str = ""):
    runner = runner or MockYabaiRunner()
    store = StateStore(state_dir=tmp_path / "state", profiles_dir=tmp_path / "profiles")
    barista_state = tmp_path / "barista_state.json"
    if locked_spaces is not None:
        barista_state.write_text(json.dumps({"spaces": {"locked_spaces": locked_spaces}}), encoding="utf-8")
    return YabaiWM(runner=runner, store=store, barista_state_path=barista_state, ax_bin=ax_bin,
                   policy_path=tmp_path / "policy.json"), runner


def test_parse_external_bar():
    assert parse_external_bar("all:28:0", is_main_display=True) == (28.0, 0.0)
    assert parse_external_bar("all:28:12", is_main_display=False) == (28.0, 12.0)
    assert parse_external_bar("main:28:0", is_main_display=True) == (28.0, 0.0)
    assert parse_external_bar("main:28:0", is_main_display=False) == (0.0, 0.0)
    assert parse_external_bar("off:28:0", is_main_display=True) == (0.0, 0.0)


def test_union_area():
    r1 = Rect(0, 0, 100, 100)
    r2 = Rect(50, 0, 100, 100)
    assert compute_union_area([r1, r2]) == pytest.approx(15000.0)
    assert compute_union_area([r1, r1]) == pytest.approx(10000.0)


def test_scene_occlusion_and_sandbox_eligibility(tmp_path):
    wm, _ = make_wm(tmp_path)
    scene = wm.build_scene()

    usable = scene["displays"][0]["usable_frame"]
    assert usable == {"x": 2.0, "y": 30.0, "w": 1496.0, "h": 968.0}

    sp3 = next(s for s in scene["spaces"] if s["index"] == 3)
    assert sp3["eligible_for_sandbox"] is True
    assert scene["summary"]["eligible_sandbox_spaces"] == [3]

    w_cursor = next(w for w in scene["windows"] if w["id"] == 10)
    w_term = next(w for w in scene["windows"] if w["id"] == 11)
    assert w_cursor["occluded_pct"] == 0.0
    assert w_cursor["computer_use_ready"] is True
    assert w_cursor["cu_block_reasons"] == []
    assert w_term["occluded_pct"] == 50.0
    assert w_term["computer_use_ready"] is False
    assert w_term["cu_block_reasons"] == ["occluded:50.0%"]
    assert w_term["occluded_by"][0]["id"] == 10


def test_barista_locked_space_not_eligible(tmp_path):
    wm, _ = make_wm(tmp_path, locked_spaces={"3": True})
    scene = wm.build_scene()
    sp3 = next(s for s in scene["spaces"] if s["index"] == 3)
    assert sp3["barista_locked"] is True
    assert sp3["eligible_for_sandbox"] is False


def test_sandbox_acquire_reuses_then_creates_with_uuid_check(tmp_path, monkeypatch):
    monkeypatch.setenv("YABAI_WM_NO_BARISTA_NOTIFY", "1")
    wm, runner = make_wm(tmp_path)

    lease1 = wm.sandbox_acquire(owner="agent-a", layout="float", label="qa-1")
    assert lease1["space_index"] == 3
    assert lease1["created_space"] is False

    lease2 = wm.sandbox_acquire(owner="agent-b", layout="bsp")
    assert lease2["space_index"] == 4
    assert lease2["space_uuid"] == "SP-NEW-4"
    assert lease2["created_space"] is True

    runner.create_space_noop = True
    with pytest.raises(YabaiError, match="no new Space UUID appeared"):
        wm.sandbox_acquire(owner="agent-c")


def test_sandbox_launch_release_and_reap_all(tmp_path, monkeypatch):
    monkeypatch.setenv("YABAI_WM_NO_BARISTA_NOTIFY", "1")
    wm, runner = make_wm(tmp_path)
    lease = wm.sandbox_acquire(owner="browser-qa")

    def fake_popen(cmd, **kwargs):
        runner.windows.append({
            "id": 99,
            "pid": 9999,
            "app": "Preview",
            "title": "Screenshot.png",
            "space": lease["space_index"],
            "display": 1,
            "frame": {"x": 100.0, "y": 100.0, "w": 600.0, "h": 500.0},
            "is-visible": False,
            "has-focus": False,
            "is-floating": True,
            "is-minimized": False,
            "is-hidden": False,
            "is-sticky": False,
            "sub-layer": "below",
            "subrole": "AXStandardWindow",
        })
        return mock.MagicMock()

    with mock.patch("yaya.subprocess.Popen", side_effect=fake_popen):
        res = wm.sandbox_launch(lease_id=lease["lease_id"], app="Preview", wait_sec=2.0)

    assert res["window"]["id"] == 99
    assert res["computer_use_target"]["pid"] == 9999
    assert any(r.get("label") == res["rule_label"] for r in runner.rules)

    reaped = wm.sandbox_reap_all()
    assert len(reaped["released"]) == 1
    assert not any(r.get("label") == res["rule_label"] for r in runner.rules)
    assert not any(w["id"] == 99 for w in runner.windows)


def test_arrange_safety_and_presets(tmp_path):
    wm, _ = make_wm(tmp_path)

    with pytest.raises(YabaiError, match="refusing to rearrange non-leased occupied space"):
        wm.arrange("side-by-side", space=1)

    plan = wm.arrange("side-by-side", space=1, ratio=0.6, allow_occupied=True, dry_run=True)
    assert len(plan["plan"]) == 2
    f0 = plan["plan"][0]["target_frame"]
    f1 = plan["plan"][1]["target_frame"]
    assert f0["w"] == pytest.approx(895.2, abs=0.2)
    assert f1["w"] == pytest.approx(596.8, abs=0.2)
    assert f1["x"] == pytest.approx(f0["x"] + f0["w"] + 4.0, abs=0.2)

    applied = wm.arrange("focus-and-stack", space=1, ratio=0.6, allow_occupied=True, dry_run=False)
    assert applied["verified"] is not None
    assert len(applied["verified"]) == 2


def test_snapshot_save_diff_and_uuid_restore(tmp_path):
    wm, runner = make_wm(tmp_path)
    saved = wm.snapshot_save("baseline")
    assert saved["windows"] == 3

    for w in runner.windows:
        if w["id"] == 20:
            w["space"] = 1
            w["frame"]["w"] = 400.0
    for s in runner.spaces:
        if s["uuid"] == "SP-2":
            s["index"] = 5

    diff = wm.snapshot_diff("baseline")
    assert diff["drifted"] is True
    assert any(m["id"] == 20 for m in diff["moved"])
    assert any(r["id"] == 20 for r in diff["resized"])

    restored = wm.snapshot_restore("baseline", dry_run=False)
    assert ["window", "20", "--space", "5"] in restored["commands"]
    w20 = next(w for w in runner.windows if w["id"] == 20)
    assert w20["space"] == 5
    assert w20["frame"]["w"] == 800.0


def test_scoped_rules_protection_and_prune(tmp_path):
    wm, runner = make_wm(tmp_path)
    added = wm.add_agent_rule(label="my-app", app_regex="^Safari$", space=3, manage="off")
    assert added["label"] == f"{AGENT_RULE_PREFIX}my-app"

    with pytest.raises(YabaiError, match="refusing to remove non-agent rule"):
        wm.remove_rule("barista-level-base")

    pruned = wm.prune_agent_rules()
    assert pruned["removed"] == [f"{AGENT_RULE_PREFIX}my-app"]
    assert any(r.get("label") == "barista-level-base" for r in runner.rules)


def test_capture_and_assert_changed_detects_pixel_delta_and_modal(tmp_path):
    wm, runner = make_wm(tmp_path)
    before = tmp_path / "before.png"
    before.write_bytes(b"PNG-BEFORE")

    def fake_run(cmd, **kwargs):
        # Mock screencapture writing identical or different bytes
        out_path = Path(cmd[-1])
        out_path.write_bytes(b"PNG-BEFORE")
        return mock.MagicMock(returncode=0, stdout="", stderr="")

    # No visual change & no modal -> changed=False
    with mock.patch("yaya.subprocess.run", side_effect=fake_run):
        res_same = wm.assert_changed("10", before, wait_ms=0)
    assert res_same["changed"] is False
    assert "no visual change" in res_same["diagnosis"]

    # Now add a modal sheet for same PID (500) -> dialog_appeared=True!
    baseline_ids = {10}
    runner.windows.append({
        "id": 999,
        "pid": 500,
        "app": "Cursor",
        "title": "Save As",
        "space": 1,
        "display": 1,
        "frame": {"x": 200.0, "y": 200.0, "w": 400.0, "h": 300.0},
        "is-visible": True,
        "has-focus": True,
        "is-floating": True,
        "is-minimized": False,
        "is-hidden": False,
        "is-sticky": False,
        "sub-layer": "normal",
        "subrole": "AXSheet",
    })
    with mock.patch("yaya.subprocess.run", side_effect=fake_run):
        res_modal = wm.assert_changed("10", before, wait_ms=0, known_window_ids=baseline_ids)
    assert res_modal["changed"] is True
    assert res_modal["dialog_appeared"] is True
    assert res_modal["new_dialogs"][0]["id"] == 999


def test_wait_for_signal_matches_and_cleans_up(tmp_path):
    wm, runner = make_wm(tmp_path)

    def fire_dialog(sig_rec):
        assert sig_rec["label"].startswith(AGENT_SIGNAL_PREFIX)
        # Extract log path from action string and simulate yabai firing the signal asynchronously
        action = sig_rec["action"]
        log_path = action.split('>> "')[1].split('"')[0]

        def _trigger():
            time.sleep(0.05)
            runner.windows.append({
                "id": 777,
                "pid": 500,
                "app": "Cursor",
                "title": "Confirm",
                "space": 1,
                "display": 1,
                "frame": {"x": 100.0, "y": 100.0, "w": 300.0, "h": 200.0},
                "is-visible": True,
                "has-focus": True,
                "is-floating": True,
                "is-minimized": False,
                "is-hidden": False,
                "is-sticky": False,
                "sub-layer": "normal",
                "subrole": "AXDialog",
            })
            Path(log_path).write_text("777\n", encoding="utf-8")

        threading.Thread(target=_trigger, daemon=True).start()

    runner.on_signal_added = fire_dialog
    res = wm.wait_for("dialog", app_regex="^Cursor$", timeout_sec=2.0)
    assert res["matched"] is True
    assert res["window"]["id"] == 777
    # Signal must be removed in finally block!
    assert runner.signals == []


def test_ax_tree_and_ax_action_dispatch(tmp_path):
    wm, _ = make_wm(tmp_path, ax_bin="/fake/yabai-ax")

    def fake_run(cmd, **kwargs):
        if cmd[1] == "tree":
            return mock.MagicMock(
                returncode=0,
                stdout=json.dumps({"ax_trusted": True, "pid": 500, "window_id": 10, "node_count": 2, "nodes": []}),
                stderr="",
            )
        return mock.MagicMock(
            returncode=0,
            stdout=json.dumps({"ok": True, "performed": "AXPress", "matched_count": 1}),
            stderr="",
        )

    with mock.patch("yaya.subprocess.run", side_effect=fake_run):
        tree = wm.ax_tree("Cursor", interactive_only=True)
        act = wm.ax_action("10", role="AXButton", title_regex="Save")
    assert tree["ax_trusted"] is True
    assert tree["app"] == "Cursor"
    assert act["ok"] is True


def test_profile_save_apply_and_undo(tmp_path):
    wm, runner = make_wm(tmp_path)
    saved = wm.profile_save("my-vibe", space=1, preset="side-by-side", ratio=0.6)
    assert saved["profile"]["apps"][0]["app"] == "Cursor"
    assert any(p["name"] == "my-vibe" for p in wm.store.list_profiles())

    # Apply profile (moves/arranges + saves automatic undo snapshot)
    applied = wm.profile_apply("my-vibe", space=1, dry_run=False)
    assert applied["undo_snapshot"] == "_pre_profile_my-vibe"
    assert len(applied["placed_window_ids"]) == 2

    # Undo restores the exact pre-profile snapshot
    undone = wm.profile_undo("my-vibe", dry_run=False)
    assert undone["errors"] == []
    w10 = next(w for w in runner.windows if w["id"] == 10)
    assert w10["frame"]["w"] == 1000.0


def test_mcp_server_dispatch_and_protocol(tmp_path):
    wm, _ = make_wm(tmp_path)
    init = handle_request(wm, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["serverInfo"]["name"] == "yaya-mcp"

    listed = handle_request(wm, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    tool_names = {t["name"] for t in listed["result"]["tools"]}
    assert len(TOOLS) == 4
    assert tool_names == {"yaya_observe", "yaya_sandbox", "yaya_layout", "yaya_act"}

    call = handle_request(wm, {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "yaya_observe", "arguments": {"mode": "scene"}},
    })
    payload = json.loads(call["result"]["content"][0]["text"])
    assert payload["eligible_sandbox_spaces"] == [3]
    assert isinstance(payload["windows"][0]["f"], list)

    prof = handle_request(wm, {
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {"name": "yaya_layout", "arguments": {"action": "profile_list"}},
    })
    assert isinstance(json.loads(prof["result"]["content"][0]["text"]), list)

    err = handle_request(wm, {
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {"name": "nonexistent", "arguments": {}},
    })
    assert err["error"]["code"] == -32601


def test_ax_tree_query_filter_and_compact(tmp_path):
    wm, _ = make_wm(tmp_path, ax_bin="/fake/yabai-ax")
    fake_tree = {
        "ax_trusted": True,
        "pid": 500,
        "window_id": 10,
        "node_count": 2,
        "nodes": [
            {"role": "AXButton", "title": "Save", "enabled": True, "actions": ["AXPress"], "frame": {"x": 10, "y": 20, "w": 80, "h": 30, "rel_x": 10, "rel_y": 20}},
            {"role": "AXButton", "title": "Cancel", "enabled": False, "actions": ["AXPress"], "frame": {"x": 100, "y": 20, "w": 80, "h": 30, "rel_x": 100, "rel_y": 20}},
        ],
    }
    with mock.patch("yaya.subprocess.run", return_value=mock.MagicMock(returncode=0, stdout=json.dumps(fake_tree), stderr="")):
        res = wm.ax_tree("Cursor", interactive_only=True, query="save", compact=True)
    assert res["count"] == 1
    assert res["nodes"][0]["title"] == "Save"
    assert "enabled" not in res["nodes"][0]  # default true omitted in compact mode
    assert res["nodes"][0]["f"] == [10, 20, 80, 30]


def test_os_guard_defers_when_launchpad_or_mission_control_active(tmp_path):
    wm, _ = make_wm(tmp_path, ax_bin="/fake/yabai-ax")
    busy = json.dumps({
        "launchpad_active": True,
        "mission_control_active": False,
        "safe_to_mutate_spaces": False,
        "blockers": ["launchpad_active"],
    })
    with mock.patch("yaya.subprocess.run", return_value=mock.MagicMock(returncode=0, stdout=busy, stderr="")):
        with pytest.raises(YabaiError, match="launchpad_active"):
            wm.wait_until_safe(timeout_sec=0.05)


def test_sandbox_release_refuses_space_destroy_if_windows_remain(tmp_path, monkeypatch):
    monkeypatch.setenv("YABAI_WM_NO_BARISTA_NOTIFY", "1")
    monkeypatch.setenv("YABAI_WM_HUD", "0")
    wm, runner = make_wm(tmp_path)
    # Acquire creates Space 4 (by making Space 3 occupied first)
    runner.windows.append({
        "id": 30, "pid": 700, "app": "Finder", "title": "Home", "space": 3, "display": 1,
        "frame": {"x": 0.0, "y": 30.0, "w": 600.0, "h": 400.0},
        "is-visible": False, "has-focus": False, "is-floating": True, "is-minimized": False,
        "is-hidden": False, "is-sticky": False, "sub-layer": "below", "subrole": "AXStandardWindow",
    })
    lease = wm.sandbox_acquire(owner="spill-guard")
    assert lease["created_space"] is True
    sp_idx = lease["space_index"]

    # Place a stubborn window (not owned by lease) on the leased Space
    runner.windows.append({
        "id": 888, "pid": 8888, "app": "StubbornApp", "title": "Unsaved", "space": sp_idx, "display": 1,
        "frame": {"x": 50.0, "y": 50.0, "w": 500.0, "h": 400.0},
        "is-visible": False, "has-focus": False, "is-floating": True, "is-minimized": False,
        "is-hidden": False, "is-sticky": False, "sub-layer": "below", "subrole": "AXDialog",
    })

    # Even with destroy_space=True (and close_windows=False), MUST refuse to destroy Space
    rel = wm.sandbox_release(lease["lease_id"], destroy_space=True, close_windows=False)
    assert any("refusing to spill onto user space" in a for a in rel["actions"])
    assert any(s["index"] == sp_idx for s in runner.spaces)


def test_gc_prunes_leaked_agent_signals(tmp_path, monkeypatch):
    monkeypatch.setenv("YABAI_WM_NO_BARISTA_NOTIFY", "1")
    wm, runner = make_wm(tmp_path)
    runner.signals.append({"label": f"{AGENT_SIGNAL_PREFIX}deadbeef", "event": "window_created"})
    runner.signals.append({"label": "barista-space-change", "event": "space_changed"})

    orig_run = runner.run
    def run_with_sig_list(*args, **kwargs):
        if args[:2] == ("signal", "--list"):
            return json.dumps(runner.signals)
        return orig_run(*args, **kwargs)
    runner.run = run_with_sig_list

    res = wm.sandbox_gc()
    assert res["pruned_signals"] == [f"{AGENT_SIGNAL_PREFIX}deadbeef"]
    assert [s["label"] for s in runner.signals] == ["barista-space-change"]


def test_config_get_set_tune_export_and_user_config(tmp_path):
    cfg_path = tmp_path / "yaya-config.json"
    wm, runner = make_wm(tmp_path)
    wm.config_path = cfg_path

    init_res = wm.init_user_config()
    assert init_res["created"] is True
    assert cfg_path.exists()
    assert wm.init_user_config()["created"] is False

    res_set = wm.config_set("window_gap", "8")
    assert res_set["actual"] == "8"
    assert wm.config_get_all("window_gap") == {"window_gap": "8"}

    dry = wm.config_tune("airy", dry_run=True)
    assert dry["settings"]["window_gap"] == "8"
    live = wm.config_tune("razor", dry_run=False)
    assert live["preset"] == "razor"
    assert runner.config["window_gap"] == "2"

    exp = wm.config_export()
    assert exp["version"] == "yabai-v7.1.18"
    assert "config" in exp and "rules" in exp and "signals" in exp


def test_win_focus_summon_scratchpad_swap_nudge(tmp_path):
    wm, runner = make_wm(tmp_path)

    # Summon Safari (currently on Space 2) to Space 1 and focus
    sum_res = wm.win_summon("Safari", layout="center")
    assert sum_res["to_space"] == 1
    safari = next(w for w in runner.windows if w["app"] == "Safari")
    assert safari["space"] == 1
    assert safari["has-focus"] is True

    # Scratchpad toggle: Safari is currently focused on Space 1 -> stashes (minimizes)
    stashed = wm.win_scratchpad("Safari")
    assert stashed["action"] == "stashed"
    assert safari["is-minimized"] is True

    # Scratchpad toggle again: deminimizes, centers, and focuses
    shown = wm.win_scratchpad("Safari", width_frac=0.6, height_frac=0.6)
    assert shown["action"] == "shown"
    assert safari["is-minimized"] is False
    assert safari["has-focus"] is True

    # Nudge and swap
    orig_x = safari["frame"]["x"]
    wm.win_nudge("right", step=50, target=str(safari["id"]))
    assert safari["frame"]["x"] == orig_x + 50.0
    assert wm.win_swap("west") == {"swapped": "west"}


def test_space_switch_by_label_and_space_clean(tmp_path):
    wm, runner = make_wm(tmp_path)

    # Switch by Space label ("work" -> space 1)
    sw = wm.space_switch("work")
    assert sw["switched_to"] == 1
    assert sw["label"] == "work"

    # Space 3 is empty, non-visible, unlocked -> clean destroys Space 3 only
    dry = wm.space_clean(dry_run=True)
    assert [s["index"] for s in dry["destroyed"]] == [3]
    real = wm.space_clean(dry_run=False)
    assert [s["index"] for s in real["destroyed"]] == [3]
    assert [s["index"] for s in runner.spaces] == [1, 2]


def test_mcp_extended_config_and_win_actions(tmp_path):
    wm, _ = make_wm(tmp_path)
    cfg = handle_request(wm, {
        "jsonrpc": "2.0",
        "id": 10,
        "method": "tools/call",
        "params": {"name": "yaya_observe", "arguments": {"mode": "config", "target": "external_bar"}},
    })
    assert json.loads(cfg["result"]["content"][0]["text"]) == {"external_bar": "all:28:0"}

    tuned = handle_request(wm, {
        "jsonrpc": "2.0",
        "id": 11,
        "method": "tools/call",
        "params": {"name": "yaya_layout", "arguments": {"action": "config_tune", "preset": "airy", "dry_run": True}},
    })
    assert json.loads(tuned["result"]["content"][0]["text"])["preset"] == "airy"

    sw = handle_request(wm, {
        "jsonrpc": "2.0",
        "id": 12,
        "method": "tools/call",
        "params": {"name": "yaya_act", "arguments": {"action": "space_switch", "target": "work"}},
    })
    assert json.loads(sw["result"]["content"][0]["text"])["switched_to"] == 1


def test_mcp_schema_budget_and_missing_arg_is_tool_error(tmp_path):
    assert len(TOOLS) == 4
    payload = json.dumps(TOOLS, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert len(payload) < 5000, f"MCP schema exceeded 5 KB: {len(payload)} bytes"

    wm, _ = make_wm(tmp_path)
    missing = handle_request(wm, {
        "jsonrpc": "2.0",
        "id": 99,
        "method": "tools/call",
        "params": {"name": "yaya_observe", "arguments": {"mode": "window"}},
    })
    # Missing required argument must return a tool error, NOT JSON-RPC -32601 method-not-found
    assert "error" not in missing
    assert missing["result"]["isError"] is True
    assert "missing required argument: target" in missing["result"]["content"][0]["text"]


def test_policy_guard_enforces_denylist_secure_field_global_and_destructive(tmp_path):
    policy = dict(DEFAULT_POLICY)

    # Denied bundle / app cannot be bypassed even with confirm_destructive=True
    with pytest.raises(YabaiError, match="policy_denied_app"):
        authorize_action(
            policy,
            {"bundle_id": "com.apple.systempreferences", "app_name": "System Settings"},
            {"title": "OK"},
            confirm_destructive=True,
        )

    # Secure text field blocked
    with pytest.raises(YabaiError, match="policy_secure_field"):
        authorize_action(
            policy,
            {"bundle_id": "com.example.App", "app_name": "App"},
            {"subrole": "AXSecureTextField"},
        )

    # Global foreground input blocked unless policy explicitly opts in
    with pytest.raises(YabaiError, match="policy_global_disabled"):
        authorize_action(
            policy,
            {"bundle_id": "com.example.App", "app_name": "App"},
            {"title": "Next"},
            foreground=True,
        )

    # Destructive label requires explicit confirmation
    with pytest.raises(YabaiError, match="confirmation_required"):
        authorize_action(
            policy,
            {"bundle_id": "com.example.App", "app_name": "App"},
            {"title": "Delete Account"},
        )
    authorize_action(
        policy,
        {"bundle_id": "com.example.App", "app_name": "App"},
        {"title": "Delete Account"},
        confirm_destructive=True,
    )


def test_diff_ax_trees_and_roi_unavailable_without_helper(tmp_path):
    before = {
        "pid": 500,
        "window_id": 10,
        "truncated": False,
        "nodes": [
            {"role": "AXButton", "identifier": "saveBtn", "title": "Save", "path": "0.1", "interactive": True},
            {"role": "AXTextField", "identifier": "nameField", "value": "", "path": "0.2", "interactive": True},
        ],
    }
    after = {
        "pid": 500,
        "window_id": 10,
        "truncated": False,
        "nodes": [
            {"role": "AXTextField", "identifier": "nameField", "value": "hello", "path": "0.2", "interactive": True},
            {"role": "AXSheet", "subrole": "AXSheet", "title": "Replace?", "path": "0.3", "interactive": False},
        ],
    }
    diff = diff_ax_trees(before, after)
    assert diff["changed"] is True
    assert diff["counts"] == {"added": 1, "removed": 1, "changed": 1}
    assert diff["new_dialogs"][0]["title"] == "Replace?"
    assert diff["changed_nodes"][0]["fields"] == ["value"]

    wm, _ = make_wm(tmp_path, ax_bin="")
    b = tmp_path / "b.png"
    a = tmp_path / "a.png"
    b.write_bytes(b"123")
    a.write_bytes(b"456")
    with pytest.raises(YabaiError, match="roi_unavailable"):
        wm.diff_images(b, a, roi="norm:0.1,0.1,0.2,0.2")


def test_som_mark_resolution_and_stale_snapshot_rejection(tmp_path):
    wm, runner = make_wm(tmp_path, ax_bin="/fake/yaya-ax")
    raw_png = tmp_path / "raw.png"
    raw_png.write_bytes(b"PNGDATA")

    def fake_run(cmd, **kwargs):
        sub = cmd[1] if cmd[0] == "/fake/yaya-ax" else ""
        if sub == "toolkit":
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "pid": 500, "toolkit": "native", "bundle_id": "com.example.Cursor", "app_name": "Cursor",
                "supported_tiers": ["ax", "window"], "window_location_symbol": True,
            }), stderr="")
        if sub == "capture":
            out_idx = cmd.index("--out") + 1
            Path(cmd[out_idx]).write_bytes(b"PNGDATA")
            return mock.MagicMock(returncode=0, stdout=json.dumps({"ok": True, "backend": "sck", "width_pt": 1000, "height_pt": 900}), stderr="")
        if sub == "som":
            out_idx = cmd.index("--out") + 1
            Path(cmd[out_idx]).write_bytes(b"MARKED")
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "path": cmd[out_idx], "ax_available": True, "width_pt": 1000, "height_pt": 900, "count": 1,
                "elements": [{"id": 1, "src": "ocr", "role": "text", "text": "Run", "bbox": [100, 50, 80, 24], "center_rel": [140, 62]}],
            }), stderr="")
        if sub == "input":
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "ok": True, "attempted": True, "toolkit": "native", "delivery_method": "window", "dispatch_status": "posted", "verified": False,
            }), stderr="")
        return mock.MagicMock(returncode=0, stdout="{}", stderr="")

    with mock.patch("yaya.subprocess.run", side_effect=fake_run):
        manifest = wm.som("10", ocr="fast")
        assert manifest["count"] == 1
        snap = manifest["snapshot"]

        # Clicking valid mark succeeds and writes audit.jsonl
        res = wm.input_action("10", "click", snapshot=snap, mark=1, tier="window")
        assert res["ok"] is True
        assert wm.store.audit_path.exists()

        # Moving window invalidates snapshot (prevents stale coordinate clicks)
        runner.windows[0]["frame"]["x"] = 250.0
        with pytest.raises(YabaiError, match="stale_som_snapshot"):
            wm.input_action("10", "click", snapshot=snap, mark=1, tier="window")


def test_macro_record_sha256_gate_and_replay_plus_vdisplay_policy(tmp_path):
    wm, _ = make_wm(tmp_path, ax_bin="/fake/yaya-ax")

    # Virtual display must be blocked by default policy
    with pytest.raises(YabaiError, match="policy_virtual_display_disabled"):
        wm.vdisplay_start("lease-test")

    def fake_run(cmd, **kwargs):
        sub = cmd[1] if cmd[0] == "/fake/yaya-ax" else ""
        if sub == "toolkit":
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "pid": 500, "toolkit": "native", "bundle_id": "com.example.Editor", "app_name": "Cursor",
                "supported_tiers": ["ax", "window"], "window_location_symbol": True,
            }), stderr="")
        if sub == "action":
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "ok": True, "delivery_method": "ax", "dispatch_status": "accepted", "performed": "AXPress",
            }), stderr="")
        return mock.MagicMock(returncode=0, stdout="{}", stderr="")

    with mock.patch("yaya.subprocess.run", side_effect=fake_run):
        wm.macro_record("save-flow", target="10")
        wm.ax_action("10", role="AXButton", title_regex="Save", action="AXPress")
        saved = wm.macro_record("save-flow", stop=True)
        assert saved["steps"] == 1
        digest = saved["sha256"]

        # Replay without human-reviewed SHA-256 must fail
        with pytest.raises(YabaiError, match="macro_review_required"):
            wm.macro_replay("save-flow", target="10")

        # Dry-run succeeds without hash; live replay succeeds with exact reviewed SHA-256
        dry = wm.macro_replay("save-flow", target="10", dry_run=True)
        assert dry["results"][0]["dry_run"] is True
        live = wm.macro_replay("save-flow", target="10", review_sha256=digest)
        assert live["results"][0]["ok"] is True


def test_closed_loop_verified_input_and_audit_redaction(tmp_path):
    wm, _ = make_wm(tmp_path, ax_bin="/fake/yaya-ax")
    seen_cmds: list[list[str]] = []
    cap_count = {"n": 0}

    def fake_run(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        sub = cmd[1] if cmd[0] == "/fake/yaya-ax" else ""
        if sub == "toolkit":
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "pid": 500, "toolkit": "native", "bundle_id": "com.example.Editor", "app_name": "Cursor",
                "supported_tiers": ["ax", "window"], "window_location_symbol": True,
            }), stderr="")
        if sub == "capture":
            cap_count["n"] += 1
            out_idx = cmd.index("--out") + 1
            Path(cmd[out_idx]).write_bytes(b"BEFORE" if cap_count["n"] == 1 else b"AFTER")
            return mock.MagicMock(returncode=0, stdout=json.dumps({"ok": True, "backend": "sck", "width_pt": 1000, "height_pt": 900}), stderr="")
        if sub == "tree":
            val = "" if cap_count["n"] <= 1 else "ok"
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "ax_trusted": True, "pid": 500, "window_id": 10, "node_count": 1,
                "nodes": [{"path": "0.0", "role": "AXTextField", "identifier": "input_box", "value": val, "interactive": True, "enabled": True, "actions": []}],
            }), stderr="")
        if sub == "input":
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "ok": True, "attempted": True, "toolkit": "native", "delivery_method": "window", "dispatch_status": "posted", "verified": False,
            }), stderr="")
        if sub == "diff-images":
            assert "--roi" in cmd
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "changed": True, "full_changed": True, "roi_changed": True, "delta_pct": 1.2, "roi_delta_pct": 14.5, "decision_basis": "roi",
            }), stderr="")
        return mock.MagicMock(returncode=0, stdout="{}", stderr="")

    with mock.patch("yaya.subprocess.run", side_effect=fake_run):
        res = wm.input_action("10", "type", value="super-secret-token", x=200.0, y=150.0, tier="window", verify=True, wait_ms=0)

    assert res["ok"] is True
    assert res["verified"] is True
    assert res["verification"]["visual_changed"] is True
    assert res["verification"]["ax_changed"] is True
    # Ensure secret typed text was passed to yaya-ax --text, NEVER logged in audit.jsonl
    input_cmd = next(c for c in seen_cmds if len(c) > 1 and c[1] == "input")
    assert "--text" in input_cmd and "super-secret-token" in input_cmd
    audit_raw = wm.store.audit_path.read_text(encoding="utf-8")
    assert "super-secret-token" not in audit_raw
    tail = wm.audit_tail(n=5)
    assert any(r.get("event") == "input.result" and r.get("verified") is True for r in tail)


def test_input_new_ops_and_som_query_flags(tmp_path):
    wm, _ = make_wm(tmp_path, ax_bin="/fake/yaya-ax")
    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        sub = cmd[1] if cmd[0] == "/fake/yaya-ax" else ""
        if sub == "toolkit":
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "pid": 500, "toolkit": "native", "bundle_id": "com.example.Editor", "app_name": "Cursor",
                "supported_tiers": ["ax", "window"], "window_location_symbol": True,
            }), stderr="")
        if sub == "capture":
            Path(cmd[cmd.index("--out") + 1]).write_bytes(b"PNG")
            return mock.MagicMock(returncode=0, stdout=json.dumps({"ok": True, "backend": "sck", "width_pt": 1000, "height_pt": 900}), stderr="")
        if sub == "som":
            Path(cmd[cmd.index("--out") + 1]).write_bytes(b"SOM")
            return mock.MagicMock(returncode=0, stdout=json.dumps({"path": cmd[cmd.index("--out") + 1], "count": 0, "elements": []}), stderr="")
        if sub == "input":
            return mock.MagicMock(returncode=0, stdout=json.dumps({"ok": True, "delivery_method": "window", "dispatch_status": "posted"}), stderr="")
        return mock.MagicMock(returncode=0, stdout="{}", stderr="")

    with mock.patch("yaya.subprocess.run", side_effect=fake_run):
        wm.som("10", query="Save|OK", no_ax=True)
        wm.input_action("10", "scroll", x=100, y=100, dx=0, dy=-5, tier="window")
        wm.input_action("10", "rightClick", x=120, y=80, tier="window")
        wm.input_action("10", "key", key_name="return", flags="cmd", tier="window")
        with pytest.raises(YabaiError, match="op=type"):
            wm.input_action("10", "type", tier="window")

    som_cmd = next(c for c in seen_cmds if len(c) > 1 and c[1] == "som")
    assert "--no-ax" in som_cmd and "--query" in som_cmd and "Save|OK" in som_cmd
    in_cmds = [c for c in seen_cmds if len(c) > 1 and c[1] == "input"]
    assert any("--op" in c and "scroll" in c and "--dy" in c and "-5" in c for c in in_cmds)
    assert any("--op" in c and "rightClick" in c for c in in_cmds)
    assert any("--op" in c and "key" in c and "--key" in c and "return" in c for c in in_cmds)


def test_mcp_schema_budget_and_audit_tail(tmp_path):
    wm, _ = make_wm(tmp_path)
    schema_bytes = len(json.dumps(TOOLS, separators=(",", ":")).encode("utf-8"))
    assert len(TOOLS) == 4
    assert schema_bytes < 5000, f"MCP schema exceeded 5 KB budget: {schema_bytes} bytes"
    resp = handle_request(wm, {
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {"name": "yaya_observe", "arguments": {"mode": "audit_tail", "max_nodes": 5}},
    })
    assert json.loads(resp["result"]["content"][0]["text"]) == []


def test_input_find_oneshot_ambiguity_and_drag(tmp_path):
    wm, _ = make_wm(tmp_path, ax_bin="/fake/yaya-ax")
    seen_cmds: list[list[str]] = []
    som_mode = {"elems": [{"id": 1, "src": "ocr", "role": "text", "text": "Deploy", "bbox": [100, 40, 80, 24], "center_rel": [140, 52]}]}

    def fake_run(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        sub = cmd[1] if cmd[0] == "/fake/yaya-ax" else ""
        if sub == "toolkit":
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "pid": 500, "toolkit": "native", "bundle_id": "com.example.Editor", "app_name": "Cursor",
                "supported_tiers": ["ax", "window"], "window_location_symbol": True,
            }), stderr="")
        if sub == "capture":
            Path(cmd[cmd.index("--out") + 1]).write_bytes(b"PNG")
            return mock.MagicMock(returncode=0, stdout=json.dumps({"ok": True, "backend": "sck", "width_pt": 1000, "height_pt": 900}), stderr="")
        if sub == "som":
            Path(cmd[cmd.index("--out") + 1]).write_bytes(b"SOM")
            return mock.MagicMock(returncode=0, stdout=json.dumps({
                "path": cmd[cmd.index("--out") + 1], "count": len(som_mode["elems"]), "elements": som_mode["elems"],
            }), stderr="")
        if sub == "input":
            return mock.MagicMock(returncode=0, stdout=json.dumps({"ok": True, "delivery_method": "window", "dispatch_status": "posted"}), stderr="")
        return mock.MagicMock(returncode=0, stdout="{}", stderr="")

    with mock.patch("yaya.subprocess.run", side_effect=fake_run):
        # Single unambiguous match succeeds in one call
        res = wm.input_action("10", "click", find="Deploy", tier="window")
        assert res["ok"] is True
        assert res["matched"]["text"] == "Deploy"
        assert res["snapshot"]

        # Ambiguous (>1) without --index fails closed
        som_mode["elems"] = [
            {"id": 1, "src": "ocr", "role": "text", "text": "Open", "bbox": [10, 10, 40, 20], "center_rel": [30, 20]},
            {"id": 2, "src": "ocr", "role": "text", "text": "Open Recent", "bbox": [10, 40, 90, 20], "center_rel": [55, 50]},
        ]
        with pytest.raises(YabaiError, match="find_ambiguous"):
            wm.input_action("10", "click", find="Open", tier="window")

        # Explicit --index disambiguates cleanly
        res2 = wm.input_action("10", "click", find="Open", index=1, tier="window")
        assert res2["matched"]["id"] == 2

        # Zero matches raises find_no_match
        som_mode["elems"] = []
        with pytest.raises(YabaiError, match="find_no_match"):
            wm.input_action("10", "click", find="Missing", tier="window")

        # Drag op forwards --to-x --to-y --steps
        res_drag = wm.input_action("10", "drag", x=10, y=20, to_x=200, to_y=150, steps=6, tier="window")
        assert res_drag["ok"] is True

    drag_cmd = next(c for c in seen_cmds if len(c) > 1 and c[1] == "input" and "drag" in c)
    assert "--to-x" in drag_cmd and "200" in drag_cmd and "--steps" in drag_cmd and "6" in drag_cmd


def test_artifact_gc_and_doctor_telemetry(tmp_path):
    wm, _ = make_wm(tmp_path)
    wm.store.captures_dir.mkdir(parents=True, exist_ok=True)
    wm.store.som_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for i in range(5):
        p = wm.store.captures_dir / f"win-10-{i}.png"
        p.write_bytes(b"X" * 1024)
        # First 3 are old (>48h), newest 2 are recent
        age = 48 * 3600 if i < 3 else 60
        os.utime(p, (now - age, now - age))
    # keep_latest=2 should prune the 3 old captures
    pruned = wm.store.prune_artifacts(max_age_hours=24.0, keep_latest=2)
    assert pruned["removed_captures"] == 3
    assert len(list(wm.store.captures_dir.glob("*.png"))) == 2

    doc = wm.doctor()
    assert "permissions" in doc and "policy" in doc and "storage" in doc
    assert doc["storage"]["captures_count"] == 2






def test_parallel_space_reservations(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setenv("YAYA_NO_BARISTA_NOTIFY", "1")
    monkeypatch.setenv("YAYA_HUD", "0")
    wm, runner = make_wm(tmp_path)
    other, _ = make_wm(tmp_path, runner)
    ready = threading.Barrier(2)

    def acquire(pair):
        agent, name = pair
        ready.wait(timeout=3)
        return agent.sandbox_acquire(name)["space_uuid"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(acquire, [(wm, "one"), (other, "two")]))
    assert len(set(result)) == 2
    assert len(wm.store.read_leases()) == 2


def test_reap_preserves_foreign_and_reused_window_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("YAYA_NO_BARISTA_NOTIFY", "1")
    monkeypatch.setenv("YAYA_HUD", "0")
    wm, runner = make_wm(tmp_path)
    lease = wm.sandbox_acquire("one")
    lid = lease["lease_id"]
    wm.store.mutate_leases(lambda rows: rows[lid].update(
        owned_windows=[{"id": 999, "pid": 777, "app": "Cursor"}]))
    runner.windows.extend(dict(runner.windows[0], id=i, space=3) for i in (999, 1000))
    assert wm.sandbox_reap_all()["pending"][0]["cleanup_pending"]
    assert not any("--close" in cmd for cmd in runner.commands)
    assert lid in wm.store.read_leases()
    runner.windows = [w for w in runner.windows if w["space"] != 3]
    assert not wm.sandbox_release(lid, close_windows=True)["cleanup_pending"]
    assert lid not in wm.store.read_leases()


def test_ax_rejects_find_cli_and_mcp(tmp_path, capsys):
    import yaya
    wm, _ = make_wm(tmp_path)
    with mock.patch.object(yaya, "YabaiWM", return_value=wm), mock.patch.object(wm, "ax_action") as act:
        assert yaya.main(["input", "10", "--op", "press", "--find", "Save"]) != 0
        captured = capsys.readouterr()
        assert "AX operations require" in captured.out + captured.err
        res = handle_request(wm, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "yaya_act", "arguments": {
                "action": "input", "op": "press", "target": "10", "find": "Save"}},
        })
        assert res["result"]["isError"]
        assert "AX operations require" in res["result"]["content"][0]["text"]
        act.assert_not_called()


def test_receiver_checks_actual_coordinates_and_window():
    from evals.run_eval import received
    events = [dict(window_number=11, kind=k, flipped_x=94, flipped_y=52, click_count=1)
              for k in ("mouseDown", "mouseUp")]
    assert received("click", events, 11)
    assert not received("click", events, 12)
    assert not received("click", [], 11)
    events[1]["flipped_y"] = 268
    assert not received("click", events, 11)


def test_sticky_overlay_excludes_unknown_windows(tmp_path):
    wm, runner = make_wm(tmp_path)
    runner.windows[0]["is-sticky"] = True
    assert not wm._space_occupied({"index": 3, "windows": [10]})
    assert wm._space_occupied({"index": 3, "windows": [10, 999]})


def test_failed_launch_cleans_one_shot_rule(tmp_path, monkeypatch):
    monkeypatch.setenv("YAYA_NO_BARISTA_NOTIFY", "1")
    monkeypatch.setenv("YAYA_HUD", "0")
    wm, runner = make_wm(tmp_path)
    lease = wm.sandbox_acquire("failure")
    before = list(runner.rules)
    with mock.patch("yaya.subprocess.Popen", side_effect=FileNotFoundError):
        with pytest.raises(FileNotFoundError):
            wm.sandbox_launch(lease["lease_id"], "Missing", command=["missing"], one_shot=True)
    assert runner.rules == before


def test_reuse_only_policy_acquire_and_clean(tmp_path, monkeypatch):
    monkeypatch.setenv("YAYA_NO_BARISTA_NOTIFY", "1")
    monkeypatch.setenv("YAYA_HUD", "0")
    wm, runner = make_wm(tmp_path)
    wm.policy_path.write_text('{"allow_space_create_destroy": false}')
    assert wm.doctor()["policy"]["path"] == str(wm.policy_path)
    assert not wm.doctor()["policy"]["allow_space_create_destroy"]
    assert wm.space_clean()["destroyed"] == []
    assert wm.sandbox_acquire("one")["space_index"] == 3
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "yaya_sandbox", "arguments": {
               "action": "acquire", "owner": "two", "create_if_needed": True}}}
    result = handle_request(wm, req)["result"]
    assert result["isError"] and "space_creation_disabled_by_policy" in result["content"][0]["text"]
    assert not any("--create" in cmd or "--destroy" in cmd for cmd in runner.commands)


@pytest.mark.parametrize("action", ["release", "gc", "reap_all"])
def test_reuse_only_keeps_previously_created_space(tmp_path, monkeypatch, action):
    monkeypatch.setenv("YAYA_NO_BARISTA_NOTIFY", "1")
    monkeypatch.setenv("YAYA_HUD", "0")
    wm, runner = make_wm(tmp_path, locked_spaces={"3": True})
    lease = wm.sandbox_acquire("one", ttl_sec=-1)
    assert lease["created_space"]
    wm.policy_path.write_text('{"allow_space_create_destroy": false}')
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "yaya_sandbox", "arguments": {
               "action": action, "lease_id": lease["lease_id"], "destroy_space": True}}}
    result = handle_request(wm, req)["result"]
    assert "space_destruction_disabled_by_policy" in result["content"][0]["text"]
    assert wm.store.read_leases() == {}
    assert not any("--destroy" in cmd for cmd in runner.commands)


def test_space_policy_rejects_string_false(tmp_path):
    wm, runner = make_wm(tmp_path)
    wm.policy_path.write_text('{"allow_space_create_destroy": "false"}')
    with pytest.raises(YabaiError, match="must be a boolean"):
        wm.space_clean()
    assert not any("--destroy" in cmd for cmd in runner.commands)


def test_expired_space_reserved_until_gc(tmp_path, monkeypatch):
    monkeypatch.setenv("YAYA_NO_BARISTA_NOTIFY", "1")
    monkeypatch.setenv("YAYA_HUD", "0")
    wm, runner = make_wm(tmp_path)
    wm.sandbox_acquire("expired", ttl_sec=-1)
    assert wm.build_scene()["summary"]["eligible_sandbox_spaces"] == []
    assert wm.space_clean()["destroyed"] == []
    with pytest.raises(YabaiError, match="no eligible"):
        wm.sandbox_acquire("next", create_if_needed=False)
    wm.sandbox_gc()
    assert wm.build_scene()["summary"]["eligible_sandbox_spaces"] == [3]
    assert not any("--destroy" in cmd for cmd in runner.commands)


def test_space_policy_cli_override(tmp_path, monkeypatch, capsys):
    import yaya
    policy = tmp_path / "reuse.json"
    policy.write_text('{"allow_space_create_destroy": false}')
    monkeypatch.setenv("YAYA_POLICY_FILE", str(policy))
    monkeypatch.setenv("YAYA_STATE_DIR", str(tmp_path / "state"))
    with mock.patch.object(yaya.YabaiRunner, "run", side_effect=AssertionError("unexpected yabai call")):
        assert yaya.main(["space", "clean"]) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == "space_destruction_disabled_by_policy"
