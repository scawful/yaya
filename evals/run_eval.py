#!/usr/bin/env python3
"""yaya Mini-MacArena live evaluation harness.

Runs deterministic, execution-based checks against the real compiled `bin/yaya-ax`
binary and an owned, non-activating `evals/test_receiver.swift` window without
touching or disturbing any user-owned windows.
"""

from __future__ import annotations

import json
import math
import os
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
AX_BIN = ROOT / "bin" / "yaya-ax"
RECEIVER_SRC = ROOT / "evals" / "test_receiver.swift"

MCP_SCRIPT = ROOT / "mcp_server.py"


def _write_png(path: Path, width: int, height: int, rgba_fn) -> None:
    """Write a minimal uncompressed-filter 8-bit RGBA PNG using Python stdlib."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            raw.extend(rgba_fn(x, y))

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b"")
    path.write_bytes(png)


def _ensure_receiver(tmp: Path) -> Path:
    RECEIVER_BIN = tmp / "yaya-eval-receiver"
    if not RECEIVER_BIN.exists() or RECEIVER_BIN.stat().st_mtime < RECEIVER_SRC.stat().st_mtime:
        subprocess.run(
            ["swiftc", "-O", "-o", str(RECEIVER_BIN), str(RECEIVER_SRC), "-framework", "AppKit"],
            check=True,
            capture_output=True,
            text=True,
        )
    return RECEIVER_BIN


def eval_mcp_budget_and_roundtrip() -> dict[str, Any]:
    t0 = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, str(MCP_SCRIPT)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin and proc.stdout
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "yaya_observe", "arguments": {"mode": "config", "target": "layout"}}},
        ]
        for r in reqs:
            proc.stdin.write(json.dumps(r) + "\n")
        proc.stdin.flush()
        proc.stdin.close()

        lines = [ln.strip() for ln in proc.stdout.read().splitlines() if ln.strip()]
        resps = [json.loads(ln) for ln in lines]
        tools = resps[1]["result"]["tools"]
        schema_bytes = len(json.dumps(tools, separators=(",", ":")).encode("utf-8"))
        ok = len(tools) == 4 and schema_bytes < 5000 and resps[0]["result"]["serverInfo"]["name"] == "yaya-mcp"
        return {
            "name": "mcp_schema_and_roundtrip",
            "ok": ok,
            "tool_count": len(tools),
            "schema_bytes": schema_bytes,
            "budget_bytes": 5000,
            "latency_ms": round((time.monotonic() - t0) * 1000, 1),
        }
    finally:
        proc.terminate()
        proc.wait(timeout=3)


def eval_roi_pixel_isolation(tmp: Path) -> dict[str, Any]:
    t0 = time.monotonic()
    img_a = tmp / "roi_a.png"
    img_b = tmp / "roi_b.png"
    _write_png(img_a, 200, 200, lambda x, y: (40, 40, 48, 255))
    _write_png(
        img_b,
        200,
        200,
        lambda x, y: (245, 245, 245, 255) if (130 <= x < 180 and 130 <= y < 180) else (40, 40, 48, 255),
    )

    p_out = subprocess.run(
        [str(AX_BIN), "diff-images", str(img_a), str(img_b), "--roi", "norm:0.0,0.0,0.5,0.5", "--min-delta-pct", "0.5"],
        text=True,
        capture_output=True,
        check=True,
    )
    p_in = subprocess.run(
        [str(AX_BIN), "diff-images", str(img_a), str(img_b), "--roi", "norm:0.5,0.5,0.5,0.5", "--min-delta-pct", "0.5"],
        text=True,
        capture_output=True,
        check=True,
    )
    d_out = json.loads(p_out.stdout)
    d_in = json.loads(p_in.stdout)
    ok = (
        (d_out.get("changed") is False)
        and (d_out.get("roi_delta_pct", 99) == 0.0)
        and (d_in.get("changed") is True)
        and (d_in.get("roi_delta_pct", 0) > 10.0)
    )
    return {
        "name": "roi_pixel_isolation",
        "ok": ok,
        "full_delta_pct": d_out.get("delta_pct"),
        "outside_roi_delta_pct": d_out.get("roi_delta_pct"),
        "inside_roi_delta_pct": d_in.get("roi_delta_pct"),
        "latency_ms": round((time.monotonic() - t0) * 1000, 1),
    }


def desktop_state():
    state = json.loads(subprocess.check_output([str(AX_BIN), "os-state", "--check-focus"], timeout=3))
    focused = state["focused_window_id"]
    if not focused and ("--live" in sys.argv or state["post_event_trusted"]):
        raise RuntimeError("cannot establish foreground window")
    return state["frontmost_pid"], focused, state["cursor"]


def received(op, events, wid):
    if not events or any(e["window_number"] != wid for e in events):
        return False
    kinds = [e["kind"] for e in events]
    def near(e, x, y):
        return math.hypot(e["flipped_x"] - x, e["flipped_y"] - y) <= 2
    if op in ("click", "doubleClick"):
        count = 2 if op == "doubleClick" else 1
        return (kinds == ["mouseDown", "mouseUp"] * count
                and all(near(e, 94, 52) for e in events)
                and events[-2]["click_count"] == count)
    if op == "drag":
        return (kinds == ["mouseDown"] + ["mouseDragged"] * 4 + ["mouseUp"]
                and all(near(e, 94 + 53*i, 52 + 45*i) for i, e in enumerate(events[:-1]))
                and near(events[-1], 306, 232))
    if op == "type":
        return all(k == "keyDown" for k in kinds) and "".join(e["chars"] for e in events) == "Yaya42"
    if op == "key":
        return kinds == ["keyDown"] and events[0]["key_code"] == 0 and events[0]["shift"]
    return kinds == ["scrollWheel"] and events[0]["delta_y"] == -40


def eval_live_receiver(tmp: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    receiver_bin = _ensure_receiver(tmp)
    baseline = desktop_state()
    ready_file = tmp / "receiver_ready.json"
    events_file = tmp / "receiver_events.json"
    proc = subprocess.Popen(
        [str(receiver_bin), "--ready", str(ready_file), "--out", str(events_file), "--duration", "30.0"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + 5.0
        while time.time() < deadline and not ready_file.exists():
            time.sleep(0.05)
        if not ready_file.exists():
            return [{"name": "live_receiver_boot", "ok": False, "error": "receiver did not write ready file"}]
        info = json.loads(ready_file.read_text(encoding="utf-8"))
        pid = int(info["pid"])
        wid = int(info["window_id"])
        frame = info["frame"]
        time.sleep(0.25)

        # 1. Toolkit classification
        t0 = time.monotonic()
        tk_proc = subprocess.run([str(AX_BIN), "toolkit", "--pid", str(pid)], text=True, capture_output=True, check=False)
        tk = json.loads(tk_proc.stdout) if tk_proc.stdout.strip() else {}
        results.append({
            "name": "toolkit_classification",
            "ok": tk.get("toolkit") == "native" and "window" in (tk.get("supported_tiers") or []),
            "toolkit": tk.get("toolkit"),
            "supported_tiers": tk.get("supported_tiers"),
            "latency_ms": round((time.monotonic() - t0) * 1000, 1),
        })

        # 2. SCK capture
        cap_png = tmp / "receiver_cap.png"
        t0 = time.monotonic()
        cap_proc = subprocess.run(
            [str(AX_BIN), "capture", "--pid", str(pid), "--window-id", str(wid), "--out", str(cap_png)],
            text=True,
            capture_output=True,
            check=False,
        )
        cap_ms = round((time.monotonic() - t0) * 1000, 1)
        cap = json.loads(cap_proc.stdout) if cap_proc.stdout.strip() else {}
        sck_ok = cap_proc.returncode == 0 and cap.get("backend") == "sck" and cap_png.exists() and cap_png.stat().st_size > 1000
        results.append({
            "name": "sck_capture_live",
            "ok": sck_ok,
            "backend": cap.get("backend"),
            "width_pt": cap.get("width_pt"),
            "height_pt": cap.get("height_pt"),
            "scale": cap.get("scale"),
            "bytes": cap_png.stat().st_size if cap_png.exists() else 0,
            "latency_ms": cap_ms,
        })

        # 3. Vision.framework SoM OCR grounding + coordinate accuracy + --query filter
        if sck_ok:
            som_png = tmp / "receiver_som.png"
            t0 = time.monotonic()
            som_proc = subprocess.run(
                [
                    str(AX_BIN), "som",
                    "--pid", str(pid),
                    "--window-id", str(wid),
                    "--image", str(cap_png),
                    "--out", str(som_png),
                    "--width-pt", str(cap.get("width_pt", 480)),
                    "--height-pt", str(cap.get("height_pt", 320)),
                    "--ocr", "accurate",
                    "--no-ax",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            som_ms = round((time.monotonic() - t0) * 1000, 1)
            som = json.loads(som_proc.stdout) if som_proc.stdout.strip() else {}
            elems = som.get("elements") or []
            alpha = next((e for e in elems if "ALPHA" in str(e.get("text", "")).upper()), None)
            beta = next((e for e in elems if "BETA" in str(e.get("text", "")).upper()), None)

            # Ground truth top-left logical centers in borderless 480x320 ProbeView (isFlipped=true):
            # ALPHA_BTN drawn at (40, 40) with 20pt mono bold (~108x24) -> center ~(94, 52)
            # BETA_TARGET drawn at (240, 220) with 20pt mono bold (~132x24) -> center ~(306, 232)
            def _err(e: dict[str, Any] | None, gx: float, gy: float) -> float | None:
                if not e or not e.get("center_rel"):
                    return None
                cx, cy = e["center_rel"]
                return round(math.hypot(float(cx) - gx, float(cy) - gy), 1)

            alpha_err = _err(alpha, 94.0, 52.0)
            beta_err = _err(beta, 306.0, 232.0)

            q_proc = subprocess.run(
                [
                    str(AX_BIN), "som",
                    "--pid", str(pid),
                    "--window-id", str(wid),
                    "--image", str(cap_png),
                    "--out", str(tmp / "receiver_som_q.png"),
                    "--width-pt", str(cap.get("width_pt", 480)),
                    "--height-pt", str(cap.get("height_pt", 320)),
                    "--ocr", "fast",
                    "--no-ax",
                    "--query", "ALPHA",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            q_som = json.loads(q_proc.stdout) if q_proc.stdout.strip() else {}
            q_elems = q_som.get("elements") or []
            query_ok = len(q_elems) >= 1 and all("ALPHA" in str(e.get("text", "")).upper() for e in q_elems)

            results.append({
                "name": "som_ocr_grounding_and_query",
                "ok": bool(alpha and beta and som_png.exists() and query_ok and (alpha_err is not None and alpha_err < 20.0) and (beta_err is not None and beta_err < 20.0)),
                "detected_alpha": alpha.get("text") if alpha else None,
                "detected_beta": beta.get("text") if beta else None,
                "alpha_center_err_pt": alpha_err,
                "beta_center_err_pt": beta_err,
                "query_alpha_count": len(q_elems),
                "latency_ms": som_ms,
            })

        point = ["--x", "94", "--y", "52"]
        common = [str(AX_BIN), "input", "--pid", str(pid), "--window-id", str(wid),
                  "--tier", "window"]
        for axis in "xywh":
            common.extend(["--win-" + axis, str(frame[axis])])
        authorized = eval_os_state_tcc()["post_event_trusted"]
        for op, args, count in [
            ("click", point, 2), ("doubleClick", point, 4),
            ("drag", point + ["--to-x", "306", "--to-y", "232", "--steps", "4"], 6),
            ("type", ["--text", "Yaya42"], 6),
            ("key", ["--keycode", "0", "--flags", "shift"], 1),
            ("scroll", point + ["--dy", "-40"], 1),
        ]:
            current = desktop_state()
            if proc.poll() is not None or pid != proc.pid or current != baseline:
                results.append({"name": "receiver_isolation", "ok": False, "exited": proc.poll(), "same_pid": pid == proc.pid, "changed": [k for k, a, b in zip(("app", "focus", "cursor"), baseline, current) if a != b]})
                break
            def recorded():
                return json.loads(events_file.read_text())["events"] if events_file.exists() else []
            time.sleep(0.15)
            start = len(recorded())
            response = json.loads(subprocess.check_output(common + ["--op", op] + args))
            deadline = time.monotonic() + 0.6
            while response.get("ok") and len(recorded()) < start + count and time.monotonic() < deadline:
                time.sleep(0.02)
            events = recorded()[start:]
            delivered = bool(response.get("ok") and received(op, events, wid))
            denied = (not authorized and not events and response.get("dispatch_status") == "rejected"
                      and response.get("reason") == "post_event_permission_denied")
            isolated = desktop_state() == baseline
            results.append({"name": "receiver_" + op, "isolated": isolated,
                            "dispatch": response.get("dispatch_status"), "received": delivered,
                            "ok": isolated and (delivered or (denied and "--live" not in sys.argv)),
                            "events": len(events) if delivered else events})
            if not isolated:
                break
        return results
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


def eval_os_state_tcc() -> dict[str, Any]:
    t0 = time.monotonic()
    proc = subprocess.run([str(AX_BIN), "os-state"], text=True, capture_output=True, check=False)
    st = json.loads(proc.stdout) if proc.stdout.strip() else {}
    has_keys = all(isinstance(st.get(k), bool) for k in ("ax_trusted", "screen_capture_trusted", "post_event_trusted"))
    return {
        "name": "os_state_tcc_preflight",
        "ok": proc.returncode == 0 and has_keys,
        "ax_trusted": st.get("ax_trusted"),
        "screen_capture_trusted": st.get("screen_capture_trusted"),
        "post_event_trusted": st.get("post_event_trusted"),
        "latency_ms": round((time.monotonic() - t0) * 1000, 1),
    }


def main() -> int:
    if not AX_BIN.exists():
        print(json.dumps({"ok": False, "error": f"missing {AX_BIN}; run ./scripts/build_ax.sh"}))
        return 1

    with tempfile.TemporaryDirectory(prefix="yaya-eval-") as td:
        tmp = Path(td)
        checks = [
            eval_mcp_budget_and_roundtrip(),
            eval_os_state_tcc(),
            eval_roi_pixel_isolation(tmp),
            *eval_live_receiver(tmp),
        ]

    passed = sum(1 for c in checks if c.get("ok"))
    report = {
        "ok": passed == len(checks),
        "passed": passed,
        "total": len(checks),
        "checks": checks,
    }
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
