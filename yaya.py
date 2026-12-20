#!/usr/bin/env python3
"""yabai-wm — Intelligent macOS window management and computer-use sandbox CLI for agents.

Zero-dependency (stdlib Python 3.10+) wrapper around yabai + native macOS tools providing:
- Compact scene graphs with usable display bounds (external_bar-aware) and 2D window occlusion analysis
- Isolated agent Space leases (acquire/launch/release/gc) with UUID-verified space creation and pre-launch exact-app rules
- Window-ID-targeted offscreen capture (`screencapture -l`) + CoreGraphics pixel-delta diffing & stuck-agent watchdog (`assert-changed`)
- Event-driven yabai signal waiting (`wait-for window-created|title-change|dialog|window-destroyed`)
- Native Swift Accessibility tree inspection and semantic actions (`ax-tree`, `ax-action` via `yabai-ax`)
- Declarative multi-window layout engine (`arrange`) + named workflow "vibe" profiles (`profile save|apply|undo`)
- Workspace snapshots, drift diffs, and UUID-aware rollback
- Scoped `agent-wm-*` rule/signal lifecycle + Barista SketchyBar event notifications
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import fcntl
from functools import wraps
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


AGENT_RULE_PREFIX = "yaya-"
AGENT_SIGNAL_PREFIX = "yaya-sig-"
SUBLAYER_RANK = {"below": 0, "normal": 1, "above": 2}
DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "yaya"
DEFAULT_CONFIG_DIR = Path.home() / ".config" / "yaya"
DEFAULT_CONFIG_FILE = DEFAULT_CONFIG_DIR / "config.json"
DEFAULT_POLICY_FILE = DEFAULT_CONFIG_DIR / "policy.json"
DEFAULT_PROFILES_DIR = DEFAULT_CONFIG_DIR / "profiles"
BUILTIN_PROFILES_DIR = Path(__file__).resolve().parent / "profiles"
DEFAULT_BARISTA_STATE = Path.home() / ".config" / "sketchybar" / "state.json"

DEFAULT_POLICY: dict[str, Any] = {
    "version": 1,
    "deny_bundle_ids": [
        "com.apple.systempreferences",
        "com.apple.keychainaccess",
        "com.apple.SecurityAgent",
        "com.apple.Passwords",
        "com.1password.1password",
        "com.agilebits.onepassword7",
        "com.bitwarden.desktop",
    ],
    "deny_app_names": [
        "System Settings",
        "Keychain Access",
        "SecurityAgent",
        "Passwords",
        "1Password",
        "Bitwarden",
        "KeePassXC",
    ],
    "destructive_title_regex": r"\b(Delete|Erase|Send|Purchase|Approve|Allow|Reset|Format)\b",
    "allow_global_input": False,
    "allow_virtual_display": False,
    "allow_space_create_destroy": True,
    "audit_required": True,
}


def resolve_policy_path(policy_path: Path | None = None) -> Path:
    return policy_path or Path(os.environ.get("YAYA_POLICY_FILE", str(DEFAULT_POLICY_FILE))).expanduser()


def load_policy(policy_path: Path | None = None) -> dict[str, Any]:
    path = resolve_policy_path(policy_path)
    if not path.exists():
        return dict(DEFAULT_POLICY)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise YabaiError(f"malformed policy file (expected JSON object): {path}")
        if not isinstance(data.get("allow_space_create_destroy", True), bool):
            raise YabaiError(f"allow_space_create_destroy must be a boolean in {path}")
        merged = dict(DEFAULT_POLICY)
        merged.update(data)
        return merged
    except json.JSONDecodeError as exc:
        raise YabaiError(f"malformed policy file {path}: {exc}") from exc


def authorize_action(
    policy: dict[str, Any],
    identity: dict[str, Any],
    element: dict[str, Any] | None = None,
    *,
    confirm_destructive: bool = False,
    foreground: bool = False,
) -> None:
    """Central policy gate enforced across ax-action, input, macro replay, and MCP."""
    bundle = str(identity.get("bundle_id") or "").casefold()
    app = str(identity.get("app_name") or identity.get("app") or "").casefold()
    denied_ids = {str(v).casefold() for v in policy.get("deny_bundle_ids", [])}
    denied_apps = {str(v).casefold() for v in policy.get("deny_app_names", [])}

    if (bundle and bundle in denied_ids) or (app and app in denied_apps):
        raise YabaiError(f"policy_denied_app: '{identity.get('app_name') or identity.get('app') or bundle}'")

    elem = element or {}
    if elem.get("subrole") == "AXSecureTextField":
        raise YabaiError("policy_secure_field: refusing to interact with AXSecureTextField")

    if foreground and not policy.get("allow_global_input", False):
        raise YabaiError("policy_global_disabled: set allow_global_input=true in ~/.config/yaya/policy.json")

    pattern = str(policy.get("destructive_title_regex") or "")
    if pattern:
        label = " ".join(
            str(elem.get(k) or "")
            for k in ("title", "description", "text", "identifier")
        )
        if label and re.search(pattern, label, re.IGNORECASE) and not confirm_destructive:
            raise YabaiError(
                f"confirmation_required: target '{label.strip()}' matches destructive_title_regex (pass --confirm-destructive)"
            )


def diff_ax_trees(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compute a compact semantic diff between two unfiltered AX tree snapshots."""
    if (before.get("pid"), before.get("window_id")) != (after.get("pid"), after.get("window_id")):
        raise YabaiError("ax_target_changed")

    old_nodes = before.get("nodes", [])
    new_nodes = after.get("nodes", [])
    modal_roles = {"AXSheet", "AXDialog", "AXSystemDialog"}

    def _is_modal(node: dict[str, Any]) -> bool:
        return node.get("role") in modal_roles or node.get("subrole") in modal_roles

    def _is_relevant(node: dict[str, Any]) -> bool:
        return (
            bool(node.get("interactive", False))
            or _is_modal(node)
            or bool(set(node.get("actions", [])) & {"AXPress", "AXConfirm", "AXShowMenu"})
        )

    def _id_counts(nodes: list[dict[str, Any]]) -> Counter[tuple[str, str]]:
        return Counter(
            (str(n.get("role", "")), str(n["identifier"]))
            for n in nodes
            if n.get("identifier")
        )

    old_ids = _id_counts(old_nodes)
    new_ids = _id_counts(new_nodes)

    def _index(nodes: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
        out: dict[tuple[str, str, str], dict[str, Any]] = {}
        for idx, n in enumerate(nodes):
            if not _is_relevant(n):
                continue
            role = str(n.get("role", ""))
            ident = str(n.get("identifier") or "")
            pair = (role, ident)
            if ident and max(old_ids[pair], new_ids[pair]) == 1:
                key = ("id", role, ident)
            else:
                key = ("path", role, str(n.get("path", f"idx:{idx}")))
            out[key] = n
        return out

    old = _index(old_nodes)
    new = _index(new_nodes)

    def _brief(n: dict[str, Any]) -> dict[str, Any]:
        return {k: n[k] for k in ("role", "subrole", "identifier", "title", "path") if n.get(k)}

    added = sorted(new.keys() - old.keys())
    removed = sorted(old.keys() - new.keys())
    changed = []
    for k in sorted(old.keys() & new.keys()):
        fields = [f for f in ("title", "value", "enabled") if old[k].get(f) != new[k].get(f)]
        if fields:
            changed.append({**_brief(new[k]), "fields": fields})

    new_dialogs = [
        _brief(n)
        for k, n in new.items()
        if _is_modal(n) and (k not in old or not _is_modal(old[k]))
    ]
    return {
        "changed": bool(added or removed or changed or new_dialogs),
        "added": [_brief(new[k]) for k in added[:20]],
        "removed": [_brief(old[k]) for k in removed[:20]],
        "changed_nodes": changed[:20],
        "new_dialogs": new_dialogs[:10],
        "counts": {"added": len(added), "removed": len(removed), "changed": len(changed)},
        "partial": bool(before.get("truncated") or after.get("truncated")),
    }

DEFAULT_USER_CONFIG: dict[str, Any] = {
    "hud_enabled": True,
    "hud_color": "peach",
    "hud_duration": 1.4,
    "os_guard_timeout_sec": 4.0,
    "scratchpad_width_frac": 0.72,
    "scratchpad_height_frac": 0.72,
    "default_profile_ratio": 0.56,
}

YABAI_CONFIG_KEYS = [
    "layout",
    "top_padding",
    "bottom_padding",
    "left_padding",
    "right_padding",
    "window_gap",
    "split_type",
    "split_ratio",
    "auto_balance",
    "window_animation_duration",
    "window_shadow",
    "window_opacity",
    "active_window_opacity",
    "normal_window_opacity",
    "external_bar",
    "focus_follows_mouse",
    "mouse_follows_focus",
    "mouse_modifier",
]

YABAI_TUNE_PRESETS: dict[str, dict[str, str]] = {
    "razor": {
        "top_padding": "2",
        "bottom_padding": "2",
        "left_padding": "2",
        "right_padding": "2",
        "window_gap": "2",
        "window_animation_duration": "0.0",
        "window_shadow": "off",
        "window_opacity": "off",
    },
    "airy": {
        "top_padding": "10",
        "bottom_padding": "10",
        "left_padding": "10",
        "right_padding": "10",
        "window_gap": "8",
        "window_animation_duration": "0.0",
        "window_shadow": "float",
        "window_opacity": "off",
    },
    "focus": {
        "top_padding": "4",
        "bottom_padding": "4",
        "left_padding": "4",
        "right_padding": "4",
        "window_gap": "4",
        "window_opacity": "on",
        "active_window_opacity": "1.0",
        "normal_window_opacity": "0.92",
    },
    "presentation": {
        "top_padding": "0",
        "bottom_padding": "0",
        "left_padding": "0",
        "right_padding": "0",
        "window_gap": "0",
        "window_shadow": "off",
        "window_opacity": "off",
    },
}


def load_user_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or Path(os.environ.get("YAYA_CONFIG_FILE", str(DEFAULT_CONFIG_FILE))).expanduser()
    merged = dict(DEFAULT_USER_CONFIG)
    try:
        with path.open(encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            merged.update(data)
    except (OSError, json.JSONDecodeError):
        pass
    return merged


class YabaiError(RuntimeError):
    """Raised when yabai invocation, validation, or safety checks fail."""


@dataclass
class Rect:
    x: float
    y: float
    w: float
    h: float

    @property
    def x2(self) -> float:
        return self.x + self.w

    @property
    def y2(self) -> float:
        return self.y + self.h

    @property
    def area(self) -> float:
        return max(0.0, self.w) * max(0.0, self.h)

    def intersection(self, other: "Rect") -> "Rect | None":
        ix1 = max(self.x, other.x)
        iy1 = max(self.y, other.y)
        ix2 = min(self.x2, other.x2)
        iy2 = min(self.y2, other.y2)
        if ix2 <= ix1 or iy2 <= iy1:
            return None
        return Rect(ix1, iy1, ix2 - ix1, iy2 - iy1)

    def to_dict(self) -> dict[str, float]:
        return {
            "x": round(self.x, 1),
            "y": round(self.y, 1),
            "w": round(self.w, 1),
            "h": round(self.h, 1),
        }

    @classmethod
    def from_frame(cls, frame: dict[str, Any] | None) -> "Rect":
        frame = frame or {}
        return cls(
            float(frame.get("x", 0.0)),
            float(frame.get("y", 0.0)),
            float(frame.get("w", 0.0)),
            float(frame.get("h", 0.0)),
        )


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "item"


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_external_bar(setting: str, is_main_display: bool) -> tuple[float, float]:
    """Parse yabai external_bar setting ('all:28:0', 'main:28:0', 'off:0:0') -> (top, bottom)."""
    parts = setting.strip().split(":")
    if len(parts) != 3:
        return (0.0, 0.0)
    scope, top_s, bottom_s = parts
    if scope == "off":
        return (0.0, 0.0)
    if scope == "main" and not is_main_display:
        return (0.0, 0.0)
    if scope not in ("all", "main"):
        return (0.0, 0.0)
    try:
        return (max(0.0, float(top_s)), max(0.0, float(bottom_s)))
    except ValueError:
        return (0.0, 0.0)


def compute_union_area(rects: list[Rect]) -> float:
    """Exact area of the union of axis-aligned rectangles via vertical sweep-line."""
    valid = [r for r in rects if r.w > 0 and r.h > 0]
    if not valid:
        return 0.0
    xs = sorted({r.x for r in valid} | {r.x2 for r in valid})
    total = 0.0
    for i in range(len(xs) - 1):
        x1, x2 = xs[i], xs[i + 1]
        dx = x2 - x1
        if dx <= 0:
            continue
        intervals = sorted((r.y, r.y2) for r in valid if r.x <= x1 and r.x2 >= x2)
        if not intervals:
            continue
        cur_y1, cur_y2 = intervals[0]
        covered_y = 0.0
        for y1, y2 in intervals[1:]:
            if y1 <= cur_y2:
                cur_y2 = max(cur_y2, y2)
            else:
                covered_y += cur_y2 - cur_y1
                cur_y1, cur_y2 = y1, y2
        covered_y += cur_y2 - cur_y1
        total += dx * covered_y
    return total


def load_barista_locked_spaces(state_path: Path | None = None) -> set[str]:
    """Read Barista's locked spaces (indices or UUIDs) without mutating Barista state."""
    path = state_path or Path(os.environ.get("BARISTA_STATE_FILE", str(DEFAULT_BARISTA_STATE)))
    try:
        with path.open(encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return set()
    if not isinstance(data, dict):
        return set()
    spaces = data.get("spaces")
    if not isinstance(spaces, dict):
        return set()
    locked = spaces.get("locked_spaces")
    if isinstance(locked, list):
        return {str(x) for x in locked if str(x)}
    if isinstance(locked, dict):
        return {str(k) for k, v in locked.items() if k and v}
    return set()


def find_ax_helper() -> str | None:
    for var in ("YAYA_AX_BIN", "YABAI_AX_BIN"):
        env = os.environ.get(var)
        if env and os.access(env, os.X_OK):
            return env
    root = Path(__file__).resolve().parent
    for candidate in (root / "bin" / "yaya-ax", root / "yaya-ax", root / "yabai-ax"):
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which("yaya-ax") or shutil.which("yabai-ax")


def notify_sketchybar_sandbox() -> None:
    """Best-effort event trigger so Barista's ambient sandbox pill updates with zero polling."""
    if os.environ.get("YAYA_NO_BARISTA_NOTIFY") == "1" or os.environ.get("YABAI_WM_NO_BARISTA_NOTIFY") == "1":
        return
    sb = shutil.which("sketchybar")
    if not sb:
        return
    try:
        subprocess.Popen(
            [sb, "--trigger", "agent_sandbox_update"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


class YabaiRunner:
    """Thin subprocess interface to yabai -m, mockable for unit tests."""

    def __init__(self, binary: str | None = None, timeout: float = 3.0):
        self.binary = (
            binary
            or os.environ.get("BARISTA_YABAI_BIN")
            or os.environ.get("YABAI_BIN")
            or shutil.which("yabai")
            or "/opt/homebrew/bin/yabai"
        )
        self.timeout = timeout

    def run(self, *args: str, timeout: float | None = None) -> str:
        cmd = [self.binary, "-m", *args]
        try:
            proc = subprocess.run(
                cmd,
                text=True,
                capture_output=True,
                timeout=timeout or self.timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise YabaiError(f"yabai binary not found at {self.binary}") from exc
        except subprocess.TimeoutExpired as exc:
            raise YabaiError(f"yabai timed out after {timeout or self.timeout}s: {' '.join(args)}") from exc
        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise YabaiError(f"yabai -m {' '.join(args)} failed: {err}")
        return proc.stdout

    def query(self, *args: str, timeout: float | None = None) -> Any:
        raw = self.run(*args, timeout=timeout).strip()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise YabaiError(f"invalid JSON from yabai -m {' '.join(args)}: {exc}") from exc

    def config_get(self, key: str, default: str = "") -> str:
        try:
            return self.run("config", key).strip()
        except YabaiError:
            return default

    def version(self) -> str:
        try:
            proc = subprocess.run(
                [self.binary, "--version"],
                text=True,
                capture_output=True,
                timeout=2.0,
                check=False,
            )
            return proc.stdout.strip() or proc.stderr.strip()
        except (OSError, subprocess.TimeoutExpired):
            return ""


class StateStore:
    """Atomic flock-protected JSON store for leases, captures, profiles, and snapshots."""

    def __init__(self, state_dir: Path | None = None, profiles_dir: Path | None = None):
        env_dir = os.environ.get("YAYA_STATE_DIR") or os.environ.get("YABAI_AGENT_STATE_DIR")
        self.root = Path(state_dir or env_dir or DEFAULT_STATE_DIR).expanduser()
        self.leases_path = self.root / "leases.json"
        self.activity_path = self.root / "activity.json"
        self.audit_path = self.root / "audit.jsonl"
        self.vdisplays_path = self.root / "vdisplays.json"
        self.macro_session_path = self.root / "macro_recording.json"
        self.snapshots_dir = self.root / "snapshots"
        self.captures_dir = self.root / "captures"
        self.som_dir = self.root / "som"
        self.macros_dir = self.root / "macros"
        env_prof = os.environ.get("YAYA_PROFILES_DIR") or os.environ.get("YABAI_WM_PROFILES_DIR")
        self.profiles_dir = Path(profiles_dir or env_prof or DEFAULT_PROFILES_DIR).expanduser()

    @contextmanager
    def capture_lock(self, timeout: float = 6.0):
        """Cross-process non-blocking flock with deadline so concurrent SCK captures never hang."""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_file = self.root / "capture.lock"
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise YabaiError("capture_busy: another capture held capture.lock past deadline")
                    time.sleep(0.04)
            yield
        finally:
            os.close(fd)

    def append_audit(self, event: dict[str, Any]) -> None:
        """Append one structured JSONL record with flock + O_APPEND + fsync (never logs raw values/secrets)."""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        rec = {
            "v": 1,
            "ts_ns": time.time_ns(),
            "event_id": uuid.uuid4().hex[:12],
            **event,
        }
        payload = (json.dumps(rec, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        fd = os.open(
            self.audit_path,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            view = memoryview(payload)
            while view:
                n = os.write(fd, view)
                if n <= 0:
                    raise OSError("audit write failed")
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)

    def save_som_manifest(self, snapshot_id: str, payload: dict[str, Any]) -> Path:
        self.som_dir.mkdir(parents=True, exist_ok=True)
        path = self.som_dir / f"{_slugify(snapshot_id)}.json"
        self._atomic_write_json(path, payload)
        return path

    def load_som_manifest(self, snapshot_id: str) -> dict[str, Any]:
        path = self.som_dir / f"{_slugify(snapshot_id)}.json"
        if not path.exists():
            raise YabaiError(f"SoM snapshot not found: {snapshot_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    def storage_stats(self) -> dict[str, Any]:
        """Summarize state disk footprint across captures, SoM manifests, and audit log."""
        cap_files = list(self.captures_dir.glob("*.png")) if self.captures_dir.exists() else []
        cap_bytes = sum(p.stat().st_size for p in cap_files if p.is_file())
        som_files = list(self.som_dir.glob("*.json")) if self.som_dir.exists() else []
        audit_lines = 0
        if self.audit_path.exists():
            audit_lines = sum(1 for ln in self.audit_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip())
        return {
            "captures_count": len(cap_files),
            "captures_mb": round(cap_bytes / (1024 * 1024), 2),
            "som_manifests_count": len(som_files),
            "audit_lines": audit_lines,
        }

    def prune_artifacts(
        self,
        *,
        max_age_hours: float = 24.0,
        keep_latest: int = 40,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Prune old capture PNGs and SoM manifests while retaining the newest `keep_latest` of each."""
        cutoff = time.time() - max(0.0, max_age_hours) * 3600.0
        removed_captures = 0
        removed_som = 0
        freed_bytes = 0
        for kind, directory, pattern in (
            ("captures", self.captures_dir, "*.png"),
            ("som", self.som_dir, "*.json"),
        ):
            if not directory.exists():
                continue
            files = sorted(
                (p for p in directory.glob(pattern) if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for idx, path in enumerate(files):
                if idx < keep_latest:
                    continue
                st = path.stat()
                if st.st_mtime >= cutoff:
                    continue
                freed_bytes += st.st_size
                if not dry_run:
                    path.unlink(missing_ok=True)
                if kind == "captures":
                    removed_captures += 1
                else:
                    removed_som += 1
        return {
            "dry_run": dry_run,
            "removed_captures": removed_captures,
            "removed_som": removed_som,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        }

    def macro_path(self, name: str) -> Path:
        return self.macros_dir / f"{_slugify(name)}.json"

    def save_macro(self, name: str, payload: dict[str, Any]) -> tuple[Path, str]:
        self.macros_dir.mkdir(parents=True, exist_ok=True)
        path = self.macro_path(name)
        self._atomic_write_json(path, payload)
        return path, _sha256_file(path)

    def load_macro_with_hash(self, name: str) -> tuple[dict[str, Any], str]:
        path = self.macro_path(name)
        if not path.exists():
            raise YabaiError(f"macro not found: {name}")
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        return json.loads(raw.decode("utf-8")), digest

    def list_macros(self) -> list[dict[str, Any]]:
        if not self.macros_dir.exists():
            return []
        out = []
        for path in sorted(self.macros_dir.glob("*.json")):
            try:
                raw = path.read_bytes()
                data = json.loads(raw.decode("utf-8"))
                out.append({
                    "name": data.get("name", path.stem),
                    "bundle_id": data.get("bundle_id", ""),
                    "steps": len(data.get("steps", [])),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "path": str(path),
                })
            except (OSError, json.JSONDecodeError):
                continue
        return out

    def set_activity(
        self,
        label: str,
        owner: str = "",
        space: int | None = None,
        window_id: int | None = None,
        color: str = "peach",
        ttl_sec: float = 15.0,
    ) -> None:
        now = time.time()
        payload = {
            "active": True,
            "label": label,
            "owner": owner,
            "space": space,
            "window_id": window_id,
            "color": color,
            "updated_at": now,
            "expires_at": now + ttl_sec,
        }
        try:
            self._atomic_write_json(self.activity_path, payload)
        except OSError:
            pass
        notify_sketchybar_sandbox()

    def clear_activity(self) -> None:
        try:
            if self.activity_path.exists():
                self.activity_path.unlink()
        except OSError:
            pass
        notify_sketchybar_sandbox()

    def _lock_path(self, target: Path) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root / f".{target.name}.lock"

    def read_leases(self) -> dict[str, dict[str, Any]]:
        if not self.leases_path.exists():
            return {}
        try:
            with self.leases_path.open(encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def mutate_leases(self, fn) -> Any:
        self.root.mkdir(parents=True, exist_ok=True)
        with self._lock_path(self.leases_path).open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            leases = self.read_leases()
            result = fn(leases)
            self._atomic_write_json(self.leases_path, leases)
            return result

    def save_snapshot(self, name: str, payload: dict[str, Any]) -> Path:
        safe = _slugify(name)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        path = self.snapshots_dir / f"{safe}.json"
        self._atomic_write_json(path, payload)
        return path

    def load_snapshot(self, name: str) -> dict[str, Any]:
        safe = _slugify(name)
        path = self.snapshots_dir / f"{safe}.json"
        if not path.exists():
            raise YabaiError(f"snapshot '{name}' not found at {path}")
        with path.open(encoding="utf-8") as fh:
            return json.load(fh)

    def list_snapshots(self) -> list[dict[str, Any]]:
        if not self.snapshots_dir.exists():
            return []
        items = []
        for path in sorted(self.snapshots_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                items.append({
                    "name": data.get("name", path.stem),
                    "saved_at": data.get("saved_at"),
                    "space_filter": data.get("space_filter"),
                    "spaces": len(data.get("spaces", [])),
                    "windows": len(data.get("windows", [])),
                    "path": str(path),
                })
            except (OSError, json.JSONDecodeError):
                continue
        return items

    def save_profile(self, name: str, payload: dict[str, Any]) -> Path:
        safe = _slugify(name)
        self.profiles_dir.mkdir(parents=True, exist_ok=True)
        path = self.profiles_dir / f"{safe}.json"
        self._atomic_write_json(path, payload)
        return path

    def load_profile(self, name: str) -> dict[str, Any]:
        safe = _slugify(name)
        for directory in (self.profiles_dir, BUILTIN_PROFILES_DIR):
            path = directory / f"{safe}.json"
            if path.exists():
                with path.open(encoding="utf-8") as fh:
                    return json.load(fh)
        raise YabaiError(f"profile '{name}' not found in {self.profiles_dir} or built-ins")

    def list_profiles(self) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        for source, directory in (("builtin", BUILTIN_PROFILES_DIR), ("user", self.profiles_dir)):
            if not directory.exists():
                continue
            for path in sorted(directory.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    key = data.get("name", path.stem)
                    seen[key] = {
                        "name": key,
                        "source": source,
                        "description": data.get("description", ""),
                        "layout_preset": data.get("layout_preset", "side-by-side"),
                        "apps": [a.get("app", "") for a in data.get("apps", [])],
                        "path": str(path),
                    }
                except (OSError, json.JSONDecodeError):
                    continue
        return list(seen.values())

    @staticmethod
    def _atomic_write_json(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".yabai-agent-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def serialized_lifecycle(method):
    """Serialize selection, launch and cleanup across CLI and MCP processes."""
    @wraps(method)
    def locked(self, *args, **kwargs):
        self.store.root.mkdir(parents=True, exist_ok=True)
        with (self.store.root / "sandbox.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return method(self, *args, **kwargs)
    return locked


class YabaiWM:
    """High-level intelligent window management & computer-use engine."""

    def __init__(
        self,
        runner: YabaiRunner | None = None,
        store: StateStore | None = None,
        barista_state_path: Path | None = None,
        ax_bin: str | None = None,
        config_path: Path | None = None,
        policy_path: Path | None = None,
    ):
        self.runner = runner or YabaiRunner()
        self.store = store or StateStore()
        self.barista_state_path = barista_state_path
        self.ax_bin = ax_bin if ax_bin is not None else find_ax_helper()
        self.config_path = config_path
        self.policy_path = policy_path
        self.user_config = load_user_config(config_path)
        self._toolkit_cache: dict[tuple[int, str], dict[str, Any]] = {}

    def get_policy(self) -> dict[str, Any]:
        return load_policy(self.policy_path)

    def init_policy(self, force: bool = False) -> dict[str, Any]:
        path = resolve_policy_path(self.policy_path)
        if path.exists() and not force:
            return {"path": str(path), "created": False, "policy": load_policy(path)}
        StateStore._atomic_write_json(path, DEFAULT_POLICY)
        return {"path": str(path), "created": True, "policy": dict(DEFAULT_POLICY)}

    def _audit(self, event: dict[str, Any]) -> None:
        try:
            self.store.append_audit(event)
        except OSError as exc:
            if self.get_policy().get("audit_required", True):
                raise YabaiError(f"audit_log_failed: {exc}") from exc

    def toolkit_info(self, target: str) -> dict[str, Any]:
        info = self.inspect_window(target)
        win = info["window"]
        key = (int(win["pid"]), str(win["app"]))
        if key in self._toolkit_cache:
            return {**self._toolkit_cache[key], "window_id": win["id"]}
        if self.ax_bin:
            try:
                proc = subprocess.run(
                    [self.ax_bin, "toolkit", "--pid", str(win["pid"])],
                    text=True,
                    capture_output=True,
                    timeout=3.0,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout)
                    self._toolkit_cache[key] = data
                    return {**data, "window_id": win["id"]}
            except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
                pass
        fallback = {
            "pid": win["pid"],
            "toolkit": "unknown",
            "bundle_id": "",
            "app_name": win["app"],
            "supported_tiers": ["ax"],
            "window_location_symbol": False,
        }
        self._toolkit_cache[key] = fallback
        return {**fallback, "window_id": win["id"]}

    # ---- OS-State Safety Gate & Native Visual HUD ----

    def os_state(self) -> dict[str, Any]:
        """Probe macOS shell overlays (Launchpad, Mission Control, Spotlight, Screen Lock) and HID idle time."""
        if not self.ax_bin:
            return {
                "available": False,
                "safe_to_mutate_spaces": True,
                "blockers": [],
            }
        try:
            proc = subprocess.run(
                [self.ax_bin, "os-state"],
                text=True,
                capture_output=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                data["available"] = True
                return data
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            pass
        return {"available": False, "safe_to_mutate_spaces": True, "blockers": []}

    def wait_until_safe(self, timeout_sec: float | None = None) -> dict[str, Any]:
        """Defer space/window mutations while Launchpad, Mission Control, Spotlight, or Screen Lock is active."""
        if os.environ.get("YAYA_SKIP_OS_GUARD") == "1" or os.environ.get("YABAI_WM_SKIP_OS_GUARD") == "1":
            return {"safe_to_mutate_spaces": True, "blockers": [], "skipped": True}
        eff_timeout = float(
            timeout_sec if timeout_sec is not None else self.user_config.get("os_guard_timeout_sec", 4.0)
        )
        deadline = time.time() + max(0.0, eff_timeout)
        state = self.os_state()
        while not state.get("safe_to_mutate_spaces", True) and time.time() < deadline:
            time.sleep(0.2)
            state = self.os_state()
        if not state.get("safe_to_mutate_spaces", True):
            blockers = ", ".join(state.get("blockers", [])) or "os_shell_busy"
            raise YabaiError(
                f"deferred: macOS shell busy ({blockers}); retrying later avoids colliding with user"
            )
        return state

    def flash_hud(
        self,
        label: str,
        mode: str = "banner",
        target: str | None = None,
        color: str | None = None,
        duration: float | None = None,
    ) -> dict[str, Any]:
        """Show a non-activating, click-through macOS HUD indicator (banner or target window border)."""
        if (
            os.environ.get("YAYA_HUD") == "0"
            or os.environ.get("YABAI_WM_HUD") == "0"
            or not self.user_config.get("hud_enabled", True)
            or not self.ax_bin
        ):
            return {"shown": False, "reason": "disabled_or_missing_ax_bin"}
        eff_color = color or str(self.user_config.get("hud_color", "peach"))
        eff_dur = float(duration if duration is not None else self.user_config.get("hud_duration", 1.4))
        cmd = [self.ax_bin, "hud", "--mode", mode, "--label", label, "--color", eff_color, "--duration", str(eff_dur)]
        if mode == "border" and target:
            try:
                info = self.inspect_window(target)
                win = info["window"]
                # Only draw a window border if that window is actually visible on screen right now;
                # otherwise fall back to a non-intrusive top-right banner so we never draw ghost frames.
                if win.get("is_visible"):
                    f = win["frame"]
                    cmd += ["--frame", f"{int(f['x'])},{int(f['y'])},{int(f['w'])},{int(f['h'])}"]
                else:
                    cmd[3] = "banner"
            except YabaiError:
                cmd[3] = "banner"
        try:
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return {"shown": True, "mode": cmd[3], "label": label, "color": eff_color, "duration": eff_dur}
        except OSError as exc:
            return {"shown": False, "reason": str(exc)}

    def prune_agent_signals(self, dry_run: bool = False) -> dict[str, Any]:
        """Clean up any leaked `agent-wm-sig-*` yabai signals."""
        try:
            signals = self.runner.query("signal", "--list") or []
        except YabaiError:
            signals = []
        leaked = [
            s.get("label")
            for s in signals
            if isinstance(s, dict) and str(s.get("label", "")).startswith(AGENT_SIGNAL_PREFIX)
        ]
        if not dry_run:
            for lbl in leaked:
                try:
                    self.runner.run("signal", "--remove", lbl)
                except YabaiError:
                    pass
        return {"dry_run": dry_run, "removed": leaked}

    # ---- Yabai Config Management (`yaya config`) ----

    def init_user_config(self, force: bool = False) -> dict[str, Any]:
        path = self.config_path or Path(os.environ.get("YAYA_CONFIG_FILE", str(DEFAULT_CONFIG_FILE))).expanduser()
        if path.exists() and not force:
            return {"path": str(path), "created": False, "config": load_user_config(path)}
        StateStore._atomic_write_json(path, DEFAULT_USER_CONFIG)
        self.user_config = dict(DEFAULT_USER_CONFIG)
        return {"path": str(path), "created": True, "config": self.user_config}

    def config_get_all(self, key: str | None = None) -> dict[str, Any]:
        if key:
            return {key: self.runner.config_get(key)}
        return {k: self.runner.config_get(k) for k in YABAI_CONFIG_KEYS}

    def config_set(self, key: str, value: str, space: int | None = None) -> dict[str, Any]:
        args = ["config"]
        if space is not None:
            args += ["--space", str(space)]
        args += [key, value]
        self.runner.run(*args)
        actual = self.runner.config_get(key) if space is None else value
        return {"key": key, "value": value, "space": space, "actual": actual}

    def config_tune(self, preset: str, dry_run: bool = False) -> dict[str, Any]:
        if preset not in YABAI_TUNE_PRESETS:
            raise YabaiError(f"unknown tune preset '{preset}'; choose from {', '.join(sorted(YABAI_TUNE_PRESETS))}")
        settings = YABAI_TUNE_PRESETS[preset]
        if not dry_run:
            for k, v in settings.items():
                self.runner.run("config", k, v)
            self.flash_hud(f"yaya tune · {preset}", mode="banner", color="blue", duration=1.0)
        return {"preset": preset, "dry_run": dry_run, "settings": settings}

    def config_export(self) -> dict[str, Any]:
        try:
            signals = self.runner.query("signal", "--list") or []
        except YabaiError:
            signals = []
        return {
            "version": self.runner.version(),
            "config": self.config_get_all(),
            "rules": self.runner.query("rule", "--list") or [],
            "signals": signals,
            "user_config": self.user_config,
        }

    # ---- Smart Window & Space Operations (`yaya win`, `yaya space`) ----

    def win_focus(self, target: str) -> dict[str, Any]:
        self.wait_until_safe()
        info = self.inspect_window(target)
        win = info["window"]
        wid = str(win["id"])
        if win["is_minimized"]:
            self.runner.run("window", wid, "--deminimize")
        self.runner.run("window", wid, "--focus")
        return {"focused": win["id"], "app": win["app"], "space": win["space"]}

    def win_summon(self, target: str, layout: str | None = None) -> dict[str, Any]:
        self.wait_until_safe()
        scene = self.build_scene()
        focused_spaces = [s for s in scene["spaces"] if s["has_focus"]]
        if not focused_spaces:
            raise YabaiError("could not determine focused space")
        cur_space = int(focused_spaces[0]["index"])
        info = self.inspect_window(target)
        win = info["window"]
        wid = str(win["id"])
        if win["is_minimized"]:
            self.runner.run("window", wid, "--deminimize")
        if win["space"] != cur_space:
            self.runner.run("window", wid, "--space", str(cur_space))
        self.runner.run("window", wid, "--focus")
        if layout in ("center", "side-by-side"):
            self.arrange(
                preset=layout,
                space=cur_space,
                window_ids=[win["id"]] if layout == "center" else None,
                allow_occupied=True,
                verify=False,
            )
        return {"summoned": win["id"], "app": win["app"], "to_space": cur_space, "layout": layout}

    def win_scratchpad(
        self,
        app_regex: str,
        width_frac: float | None = None,
        height_frac: float | None = None,
    ) -> dict[str, Any]:
        """Toggle any app as a floating centered scratchpad on the active Space."""
        self.wait_until_safe()
        scene = self.build_scene()
        focused_spaces = [s for s in scene["spaces"] if s["has_focus"]]
        if not focused_spaces:
            raise YabaiError("could not determine focused space")
        cur_space = int(focused_spaces[0]["index"])
        pat = re.compile(app_regex, re.IGNORECASE)
        matches = [w for w in scene["windows"] if pat.search(w["app"]) or pat.search(w["title"])]
        if not matches:
            raise YabaiError(f"no window matching scratchpad '{app_regex}'")
        win = matches[0]
        wid = str(win["id"])

        # If currently focused on this Space -> stash (minimize)
        if win["space"] == cur_space and win["has_focus"] and not win["is_minimized"]:
            self.runner.run("window", wid, "--minimize")
            return {"action": "stashed", "window_id": win["id"], "app": win["app"]}

        # Otherwise summon, float, center, and focus
        if win["is_minimized"]:
            self.runner.run("window", wid, "--deminimize")
        if win["space"] != cur_space:
            self.runner.run("window", wid, "--space", str(cur_space))
        if not win["is_floating"]:
            self.runner.run("window", wid, "--toggle", "float")
        wf = float(width_frac if width_frac is not None else self.user_config.get("scratchpad_width_frac", 0.72))
        hf = float(height_frac if height_frac is not None else self.user_config.get("scratchpad_height_frac", 0.72))
        self.arrange(
            preset="center",
            space=cur_space,
            window_ids=[win["id"]],
            width_frac=wf,
            height_frac=hf,
            allow_occupied=True,
            verify=False,
        )
        self.runner.run("window", wid, "--focus")
        return {"action": "shown", "window_id": win["id"], "app": win["app"], "space": cur_space}

    def win_swap(self, direction: str) -> dict[str, Any]:
        if direction not in ("west", "east", "north", "south", "recent"):
            raise YabaiError(f"invalid swap direction: {direction}")
        self.runner.run("window", "--swap", direction)
        return {"swapped": direction}

    def win_nudge(self, direction: str, step: int = 60, target: str | None = None) -> dict[str, Any]:
        deltas = {"left": (-step, 0), "right": (step, 0), "up": (0, -step), "down": (0, step)}
        if direction not in deltas:
            raise YabaiError(f"invalid nudge direction: {direction}")
        dx, dy = deltas[direction]
        args = ["window"]
        if target:
            wid = self.inspect_window(target)["window"]["id"]
            args.append(str(wid))
        args += ["--move", f"rel:{dx}:{dy}"]
        self.runner.run(*args)
        return {"nudged": direction, "dx": dx, "dy": dy, "target": target or "focused"}

    def space_switch(self, target: str) -> dict[str, Any]:
        """Switch Space by index, label, or selector (next|prev|recent|first|last) with OS-shell guard."""
        self.wait_until_safe()
        if target in ("next", "prev", "recent", "first", "last") or target.isdecimal():
            self.runner.run("space", "--focus", target)
            return {"switched_to": target}
        spaces = self.runner.query("query", "--spaces") or []
        for s in spaces:
            if str(s.get("label", "")).lower() == target.lower():
                idx = str(s["index"])
                self.runner.run("space", "--focus", idx)
                return {"switched_to": int(idx), "label": s.get("label")}
        raise YabaiError(f"no space with index or label '{target}'")

    @serialized_lifecycle
    def space_clean(self, dry_run: bool = False) -> dict[str, Any]:
        """Safely destroy empty, non-visible, non-fullscreen, Barista-unlocked, unleased Spaces."""
        if not self.get_policy()["allow_space_create_destroy"]:
            return {"dry_run": dry_run, "destroyed": [], "reason": "space_destruction_disabled_by_policy"}
        self.wait_until_safe()
        scene = self.build_scene()
        # Count spaces per display so we never destroy the last Space on a display
        per_display: dict[int, int] = {}
        for s in scene["spaces"]:
            per_display[s["display"]] = per_display.get(s["display"], 0) + 1

        # Destroy from highest index downward so indices don't shift under us
        candidates = sorted(
            [s for s in scene["spaces"] if s["eligible_for_sandbox"]],
            key=lambda s: s["index"],
            reverse=True,
        )
        destroyed = []
        for sp in candidates:
            d = sp["display"]
            if per_display.get(d, 0) <= 1:
                continue
            live = self._resolve_lease_space({"space_uuid": sp["uuid"]})
            if (live["index"] != sp["index"] or live.get("display") != d
                    or live.get("is-visible") or live.get("is-native-fullscreen")
                    or self._space_occupied(live)):
                continue
            per_display[d] -= 1
            destroyed.append({"index": sp["index"], "uuid": sp["uuid"], "display": d})
            if not dry_run:
                self.runner.run("space", str(sp["index"]), "--destroy")
        return {"dry_run": dry_run, "destroyed": destroyed}

    # ---- Multi-Harness MCP Wiring (`yaya wire`) ----

    @staticmethod
    def wire_harnesses(targets: list[str], dry_run: bool = False) -> dict[str, Any]:
        """Idempotently register the slim 4-tool `yaya` MCP server across Cursor, Claude, and Codex."""
        mcp_script = str(Path(__file__).resolve().parent / "mcp_server.py")
        py_bin = shutil.which("python3") or "/opt/homebrew/bin/python3"
        results: dict[str, Any] = {}

        def _backup(path: Path) -> None:
            if path.exists() and not dry_run:
                bak = path.with_name(path.name + ".bak-yaya")
                shutil.copy2(path, bak)

        for t in targets:
            t = t.strip().lower()
            if t == "cursor":
                p = Path.home() / ".cursor" / "mcp.json"
                data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
                servers = data.setdefault("mcpServers", {})
                servers.pop("yabai-wm", None)
                servers["yaya"] = {"command": py_bin, "args": [mcp_script]}
                if not dry_run:
                    _backup(p)
                    StateStore._atomic_write_json(p, data)
                results["cursor"] = {"path": str(p), "status": "wired" if not dry_run else "would_wire"}

            elif t == "claude":
                p = Path.home() / ".claude" / "settings.json"
                data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
                servers = data.setdefault("mcpServers", {})
                servers.pop("yabai-wm", None)
                servers["yaya"] = {"command": py_bin, "args": [mcp_script]}
                if not dry_run:
                    _backup(p)
                    StateStore._atomic_write_json(p, data)
                results["claude"] = {"path": str(p), "status": "wired" if not dry_run else "would_wire"}

            elif t == "codex":
                p = Path.home() / ".codex" / "config.toml"
                text = p.read_text(encoding="utf-8") if p.exists() else ""
                block = (
                    "\n[mcp_servers.yaya]\n"
                    "enabled = true\n"
                    f'command = "{py_bin}"\n'
                    f'args = ["{mcp_script}"]\n'
                )
                if "[mcp_servers.yaya]" in text:
                    results["codex"] = {"path": str(p), "status": "already_wired"}
                else:
                    if not dry_run:
                        _backup(p)
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(text.rstrip() + "\n" + block, encoding="utf-8")
                    results["codex"] = {"path": str(p), "status": "wired" if not dry_run else "would_wire"}
            else:
                results[t] = {"error": f"unknown target '{t}' (supported: cursor, claude, codex)"}

        return {"dry_run": dry_run, "mcp_script": mcp_script, "results": results}

    # ---- Config & Geometry ----

    def layout_metrics(self) -> dict[str, Any]:
        ext_bar = self.runner.config_get("external_bar", "off:0:0")

        def _num(key: str, default: float) -> float:
            raw = self.runner.config_get(key, str(default))
            try:
                return float(raw)
            except ValueError:
                return default

        return {
            "external_bar": ext_bar,
            "top_padding": _num("top_padding", 0.0),
            "bottom_padding": _num("bottom_padding", 0.0),
            "left_padding": _num("left_padding", 0.0),
            "right_padding": _num("right_padding", 0.0),
            "window_gap": _num("window_gap", 4.0),
        }

    def usable_display_rect(self, display: dict[str, Any], metrics: dict[str, Any]) -> Rect:
        frame = Rect.from_frame(display.get("frame"))
        is_main = int(display.get("index", 1)) == 1
        top_bar, bottom_bar = parse_external_bar(metrics["external_bar"], is_main)
        x = frame.x + metrics["left_padding"]
        y = frame.y + top_bar + metrics["top_padding"]
        w = max(100.0, frame.w - metrics["left_padding"] - metrics["right_padding"])
        h = max(100.0, frame.h - top_bar - bottom_bar - metrics["top_padding"] - metrics["bottom_padding"])
        return Rect(x, y, w, h)

    # ---- Scene & Occlusion Analysis ----

    def build_scene(self, space_filter: int | None = None) -> dict[str, Any]:
        displays = self.runner.query("query", "--displays") or []
        spaces = self.runner.query("query", "--spaces") or []
        windows = self.runner.query("query", "--windows") or []
        metrics = self.layout_metrics()
        locked = load_barista_locked_spaces(self.barista_state_path)
        leases = self.store.read_leases()

        lease_by_uuid: dict[str, dict[str, Any]] = {}
        now = time.time()
        for lid, rec in leases.items():
            expires = rec.get("expires_at")
            # Expiration makes a lease eligible for GC. The reservation
            # remains in effect until cleanup actually removes the lease.
            suuid = rec.get("space_uuid")
            if suuid:
                lease_by_uuid[suuid] = {"lease_id": lid, "owner": rec.get("owner", ""),
                                        "expired": bool(expires and now > float(expires))}

        display_by_index: dict[int, dict[str, Any]] = {}
        scene_displays = []
        for d in displays:
            idx = int(d.get("index", 1))
            usable = self.usable_display_rect(d, metrics)
            rec = {
                "index": idx,
                "id": d.get("id"),
                "uuid": d.get("uuid", ""),
                "frame": Rect.from_frame(d.get("frame")).to_dict(),
                "usable_frame": usable.to_dict(),
                "spaces": d.get("spaces", []),
            }
            display_by_index[idx] = rec
            scene_displays.append(rec)

        windows_by_space: dict[int, list[dict[str, Any]]] = {}
        for w in windows:
            sp = int(w.get("space", 0))
            windows_by_space.setdefault(sp, []).append(w)

        space_by_index: dict[int, dict[str, Any]] = {}
        scene_spaces = []
        for s in spaces:
            idx = int(s.get("index", 0))
            suuid = s.get("uuid", "")
            sp_windows = windows_by_space.get(idx, [])
            is_locked = str(idx) in locked or (suuid and suuid in locked)
            lease_info = lease_by_uuid.get(suuid)
            eligible = (
                bool(suuid)
                and len(sp_windows) == 0
                and not bool(s.get("is-visible"))
                and not bool(s.get("is-native-fullscreen"))
                and not is_locked
                and lease_info is None
            )
            rec = {
                "index": idx,
                "id": s.get("id"),
                "uuid": suuid,
                "label": s.get("label", ""),
                "display": int(s.get("display", 1)),
                "type": s.get("type", "float"),
                "is_visible": bool(s.get("is-visible")),
                "has_focus": bool(s.get("has-focus")),
                "is_native_fullscreen": bool(s.get("is-native-fullscreen")),
                "window_count": len(sp_windows),
                "barista_locked": is_locked,
                "lease": lease_info,
                "eligible_for_sandbox": eligible,
            }
            space_by_index[idx] = rec
            if space_filter is None or idx == space_filter:
                scene_spaces.append(rec)

        scene_windows = []
        for sp_idx, sp_wins in sorted(windows_by_space.items()):
            if space_filter is not None and sp_idx != space_filter:
                continue
            sp_meta = space_by_index.get(sp_idx, {})
            disp_idx = int(sp_meta.get("display", 1))
            disp_meta = display_by_index.get(disp_idx)
            usable = Rect.from_frame(disp_meta["usable_frame"]) if disp_meta else Rect(0, 0, 1440, 900)

            def _z_key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int, int]:
                order_idx, win = pair
                layer = SUBLAYER_RANK.get(str(win.get("sub-layer") or "normal"), 1)
                focused = 1 if win.get("has-focus") else 0
                return (layer, focused, -order_idx)

            ranked = sorted(enumerate(sp_wins), key=_z_key, reverse=True)
            higher_rects: list[tuple[dict[str, Any], Rect]] = []
            for _, w in ranked:
                rect = Rect.from_frame(w.get("frame"))
                minimized = bool(w.get("is-minimized"))
                hidden = bool(w.get("is-hidden"))
                visible = bool(w.get("is-visible")) and not minimized and not hidden

                occluders = []
                overlap_rects = []
                if not minimized and not hidden and rect.area > 0:
                    for other_w, other_rect in higher_rects:
                        inter = rect.intersection(other_rect)
                        if inter and inter.area > 1.0:
                            overlap_rects.append(inter)
                            occluders.append({
                                "id": other_w.get("id"),
                                "app": other_w.get("app", ""),
                                "overlap_pct": round(100.0 * inter.area / rect.area, 1),
                            })
                    higher_rects.append((w, rect))

                occluded_area = compute_union_area(overlap_rects)
                occluded_pct = round(min(100.0, 100.0 * occluded_area / rect.area), 1) if rect.area > 0 else 0.0
                norm = {
                    "x": round((rect.x - usable.x) / usable.w, 3) if usable.w else 0.0,
                    "y": round((rect.y - usable.y) / usable.h, 3) if usable.h else 0.0,
                    "w": round(rect.w / usable.w, 3) if usable.w else 0.0,
                    "h": round(rect.h / usable.h, 3) if usable.h else 0.0,
                }
                block_reasons = []
                if minimized:
                    block_reasons.append("minimized")
                if hidden:
                    block_reasons.append("hidden")
                if rect.w < 40 or rect.h < 40:
                    block_reasons.append("too_small")
                if occluded_pct >= 50.0:
                    block_reasons.append(f"occluded:{occluded_pct}%")
                if not w.get("pid"):
                    block_reasons.append("no_pid")
                cu_ready = len(block_reasons) == 0
                scene_windows.append({
                    "id": w.get("id"),
                    "pid": w.get("pid"),
                    "app": w.get("app", ""),
                    "title": w.get("title", ""),
                    "space": sp_idx,
                    "display": disp_idx,
                    "frame": rect.to_dict(),
                    "normalized": norm,
                    "is_visible": visible,
                    "has_focus": bool(w.get("has-focus")),
                    "is_floating": bool(w.get("is-floating")),
                    "is_minimized": minimized,
                    "is_hidden": hidden,
                    "is_sticky": bool(w.get("is-sticky")),
                    "sub_layer": w.get("sub-layer") or "normal",
                    "subrole": w.get("subrole", ""),
                    "occluded_pct": occluded_pct,
                    "occluded_by": occluders,
                    "computer_use_ready": cu_ready,
                    "cu_block_reasons": block_reasons,
                })

        return {
            "timestamp": int(time.time()),
            "metrics": metrics,
            "displays": scene_displays,
            "spaces": scene_spaces,
            "windows": scene_windows,
            "summary": {
                "display_count": len(scene_displays),
                "space_count": len(scene_spaces),
                "window_count": len(scene_windows),
                "eligible_sandbox_spaces": [s["index"] for s in scene_spaces if s["eligible_for_sandbox"]],
                "active_leases": len(lease_by_uuid),
            },
        }

    def inspect_window(self, target: str, *, strict: bool = False) -> dict[str, Any]:
        scene = self.build_scene()
        is_numeric = str(target).isdecimal()
        if is_numeric:
            wid = int(target)
            matches = [w for w in scene["windows"] if w["id"] == wid]
        else:
            pat = re.compile(str(target), re.IGNORECASE)
            matches = [
                w for w in scene["windows"]
                if pat.search(w["app"]) or pat.search(w["title"])
            ]
        if not matches:
            raise YabaiError(f"no window matching '{target}'")
        if strict and not is_numeric and len(matches) > 1:
            ids = [m["id"] for m in matches]
            raise YabaiError(f"ambiguous_target: '{target}' matched {len(matches)} windows {ids}; specify window ID")
        win = matches[0]
        return {
            "window": win,
            "other_matches": [m["id"] for m in matches[1:]],
            "computer_use_target": {
                "scope": "app",
                "pid": win["pid"],
                "app": win["app"],
                "window_id": win["id"],
                "space": win["space"],
                "ready": win["computer_use_ready"],
                "occluded_pct": win["occluded_pct"],
                "cu_block_reasons": win["cu_block_reasons"],
            },
        }

    # ---- #1 Offscreen Window-ID Capture (SCK + legacy) & #6 Tri-Signal Watchdog ----

    def diff_images(
        self,
        before_path: str | Path,
        after_path: str | Path,
        min_delta_pct: float = 0.5,
        roi: str | None = None,
    ) -> dict[str, Any]:
        b_path = Path(before_path).expanduser()
        a_path = Path(after_path).expanduser()
        if not b_path.exists():
            raise YabaiError(f"before image not found: {b_path}")
        if not a_path.exists():
            raise YabaiError(f"after image not found: {a_path}")

        if self.ax_bin:
            cmd = [self.ax_bin, "diff-images", str(b_path), str(a_path), "--min-delta-pct", str(min_delta_pct)]
            if roi:
                cmd += ["--roi", roi]
            proc = subprocess.run(
                cmd,
                text=True,
                capture_output=True,
                timeout=5.0,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return json.loads(proc.stdout)
            if roi:
                raise YabaiError(f"roi_diff_failed: {proc.stdout.strip() or proc.stderr.strip()}")

        if roi:
            raise YabaiError("roi_unavailable: yaya-ax binary required for ROI pixel verification")

        # Fallback: exact SHA-256 comparison (only when no ROI was requested)
        h1 = _sha256_file(b_path)
        h2 = _sha256_file(a_path)
        return {
            "changed": h1 != h2,
            "delta_pct": 100.0 if h1 != h2 else 0.0,
            "sha256_before": h1,
            "sha256_after": h2,
            "fallback_mode": "sha256",
            "decision_basis": "sha256",
        }

    def capture_window(
        self,
        target: str,
        out_path: str | Path | None = None,
        max_width: int | None = None,
        diff_against: str | Path | None = None,
        min_delta_pct: float = 0.5,
        backend: str = "auto",
        roi: str | None = None,
    ) -> dict[str, Any]:
        if backend not in ("auto", "sck", "legacy"):
            raise YabaiError(f"unsupported capture backend: {backend}")
        info = self.inspect_window(target)
        win = info["window"]
        wid = win["id"]

        if out_path:
            dest = Path(out_path).expanduser()
            dest.parent.mkdir(parents=True, exist_ok=True)
        else:
            self.store.captures_dir.mkdir(parents=True, exist_ok=True)
            stamp = int(time.time() * 1000)
            dest = self.store.captures_dir / f"win-{wid}-{stamp}.png"

        fd, tmp_str = tempfile.mkstemp(prefix=".yaya-cap-", suffix=".png", dir=dest.parent)
        os.close(fd)
        tmp_path = Path(tmp_str)
        tmp_path.unlink(missing_ok=True)

        used_backend = "legacy"
        sck_meta: dict[str, Any] = {}

        try:
            with self.store.capture_lock():
                sck_ok = False
                if backend in ("auto", "sck") and self.ax_bin:
                    try:
                        proc = subprocess.run(
                            [self.ax_bin, "capture", "--pid", str(win["pid"]), "--window-id", str(wid), "--out", str(tmp_path)],
                            text=True,
                            capture_output=True,
                            timeout=6.0,
                            check=False,
                        )
                        if proc.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
                            sck_ok = True
                            used_backend = "sck"
                            if proc.stdout.strip():
                                try:
                                    sck_meta = json.loads(proc.stdout)
                                except json.JSONDecodeError:
                                    sck_meta = {}
                        elif backend == "sck":
                            raise YabaiError(f"sck capture failed for window {wid}: {proc.stdout.strip() or proc.stderr.strip()}")
                    except subprocess.TimeoutExpired:
                        if backend == "sck":
                            raise YabaiError(f"sck capture timed out for window {wid}")
                elif backend == "sck":
                    raise YabaiError("sck backend requires compiled yaya-ax binary")

                if not sck_ok:
                    sc_bin = shutil.which("screencapture") or "/usr/sbin/screencapture"
                    proc = subprocess.run(
                        [sc_bin, "-x", "-o", "-l", str(wid), str(tmp_path)],
                        text=True,
                        capture_output=True,
                        timeout=5.0,
                        check=False,
                    )
                    if proc.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
                        raise YabaiError(
                            f"screencapture failed for window {wid}: {proc.stderr.strip() or 'check Screen Recording permission'}"
                        )
                    used_backend = "legacy"

            if max_width and max_width > 0:
                sips = shutil.which("sips") or "/usr/bin/sips"
                subprocess.run(
                    [sips, "-Z", str(int(max_width)), str(tmp_path)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                    check=False,
                )

            os.replace(tmp_path, dest)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        result: dict[str, Any] = {
            "window_id": wid,
            "pid": win["pid"],
            "app": win["app"],
            "space": win["space"],
            "backend": used_backend,
            "path": str(dest),
            "bytes": dest.stat().st_size,
            "sha256": _sha256_file(dest),
        }
        for k in ("width_px", "height_px", "width_pt", "height_pt", "scale"):
            if k in sck_meta:
                result[k] = sck_meta[k]
        if diff_against:
            result["diff"] = self.diff_images(diff_against, dest, min_delta_pct=min_delta_pct, roi=roi)
        self._audit({"event": "capture", "wid": wid, "pid": win["pid"], "backend": used_backend, "bytes": result["bytes"]})
        return result

    def som(
        self,
        target: str,
        *,
        out_path: str | Path | None = None,
        ocr: str = "fast",
        prime_ax: bool = False,
        no_ax: bool = False,
        query: str | None = None,
        backend: str = "auto",
        max_width: int | None = None,
    ) -> dict[str, Any]:
        """Capture a window and run Vision.framework OCR + AX Set-of-Mark grounding."""
        ax_bin = self._require_ax_bin()
        if ocr not in ("fast", "accurate"):
            raise YabaiError(f"unsupported ocr level: {ocr} (use fast|accurate)")
        info = self.inspect_window(target)
        win = info["window"]
        wid = win["id"]
        frame = win["frame"]

        raw_cap = self.capture_window(str(wid), backend=backend, max_width=max_width)
        snap_id = uuid.uuid4().hex[:12]
        if out_path:
            marked = Path(out_path).expanduser()
            marked.parent.mkdir(parents=True, exist_ok=True)
        else:
            self.store.captures_dir.mkdir(parents=True, exist_ok=True)
            marked = self.store.captures_dir / f"som-{wid}-{snap_id}.png"

        w_pt = raw_cap.get("width_pt", frame["w"])
        h_pt = raw_cap.get("height_pt", frame["h"])
        cmd = [
            ax_bin, "som",
            "--pid", str(win["pid"]),
            "--window-id", str(wid),
            "--image", raw_cap["path"],
            "--out", str(marked),
            "--width-pt", str(w_pt),
            "--height-pt", str(h_pt),
            "--ocr", ocr,
        ]
        if prime_ax:
            cmd.append("--prime-ax")
        if no_ax:
            cmd.append("--no-ax")
        if query:
            cmd += ["--query", query]

        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=15.0, check=False)
        if proc.returncode != 0 or not proc.stdout.strip():
            raise YabaiError(f"yaya-ax som failed: {proc.stdout.strip() or proc.stderr.strip()}")
        data = json.loads(proc.stdout)
        manifest = {
            "snapshot": snap_id,
            "created_at": time.time(),
            "window_id": wid,
            "pid": win["pid"],
            "app": win["app"],
            "space": win["space"],
            "frame": frame,
            "raw_path": raw_cap["path"],
            "path": str(marked),
            "backend": raw_cap["backend"],
            "ax_available": data.get("ax_available", False),
            "width_pt": data.get("width_pt", w_pt),
            "height_pt": data.get("height_pt", h_pt),
            "count": data.get("count", len(data.get("elements", []))),
            "elements": data.get("elements", []),
        }
        self.store.save_som_manifest(snap_id, manifest)
        return manifest

    def assert_changed(
        self,
        target: str,
        before_path: str | Path,
        wait_ms: int = 300,
        min_delta_pct: float = 0.5,
        out_path: str | Path | None = None,
        known_window_ids: set[int] | None = None,
        *,
        roi: str | None = None,
        before_ax: dict[str, Any] | None = None,
        expect: str | None = None,
    ) -> dict[str, Any]:
        info = self.inspect_window(target)
        win = info["window"]
        pid = win["pid"]
        baseline_ids = known_window_ids if known_window_ids is not None else {
            w["id"]
            for w in (self.runner.query("query", "--windows") or [])
            if w.get("pid") == pid
        }

        if wait_ms > 0:
            time.sleep(wait_ms / 1000.0)

        after = self.capture_window(
            str(win["id"]),
            out_path=out_path,
            diff_against=before_path,
            min_delta_pct=min_delta_pct,
            roi=roi,
        )
        current_windows = self.runner.query("query", "--windows") or []
        new_dialogs = []
        new_windows = []
        for w in current_windows:
            if w.get("pid") != pid or w["id"] in baseline_ids:
                continue
            subrole = str(w.get("subrole", ""))
            is_modal = subrole in ("AXDialog", "AXSheet", "AXFloatingWindow", "AXSystemDialog")
            rec = {
                "id": w["id"],
                "app": w.get("app", ""),
                "title": w.get("title", ""),
                "subrole": subrole,
                "space": w.get("space"),
            }
            if is_modal:
                new_dialogs.append(rec)
            else:
                new_windows.append(rec)

        ax_diff = None
        ax_changed = False
        if before_ax is not None and self.ax_bin:
            try:
                after_ax = self.ax_tree(str(win["id"]), interactive_only=False, compact=False)
                ax_diff = diff_ax_trees(before_ax, after_ax)
                ax_changed = bool(ax_diff.get("changed", False))
            except YabaiError:
                ax_diff = {"error": "after_ax_unavailable"}

        diff = after.get("diff", {})
        visual_changed = bool(diff.get("changed", False))
        dialog_appeared = len(new_dialogs) > 0 or bool(ax_diff and ax_diff.get("new_dialogs"))
        changed = visual_changed or dialog_appeared or ax_changed

        verified = changed
        if expect == "dialog":
            verified = dialog_appeared
        elif expect == "roi":
            verified = bool(diff.get("roi_changed", visual_changed))
        elif expect == "ax":
            verified = ax_changed

        if dialog_appeared:
            diagnosis = "new modal/dialog window detected"
        elif ax_changed:
            diagnosis = f"semantic AX change confirmed ({ax_diff.get('counts')})"
        elif visual_changed:
            basis = diff.get("decision_basis", "full")
            pct = diff.get("roi_delta_pct") if basis == "roi" else diff.get("delta_pct")
            diagnosis = f"visual change confirmed via {basis} (delta={pct}%)"
        else:
            diagnosis = f"no visual change after {wait_ms}ms"

        return {
            "window_id": win["id"],
            "changed": changed,
            "verified": verified,
            "visual_changed": visual_changed,
            "ax_changed": ax_changed,
            "dialog_appeared": dialog_appeared,
            "pixel_delta": diff,
            "ax_diff": ax_diff,
            "new_dialogs": new_dialogs,
            "new_windows": new_windows,
            "after_path": after["path"],
            "diagnosis": diagnosis,
        }

    # ---- #2 Event-Driven Signal Waiting (`wait-for`) ----

    def wait_for(
        self,
        event: str,
        app_regex: str | None = None,
        title_regex: str | None = None,
        window_id: int | None = None,
        timeout_sec: float = 15.0,
    ) -> dict[str, Any]:
        event_map = {
            "window-created": "window_created",
            "title-change": "window_title_changed",
            "dialog": "window_created",
            "window-destroyed": "window_destroyed",
        }
        if event not in event_map:
            raise YabaiError(f"unsupported wait-for event: {event}")

        yabai_event = event_map[event]
        app_pat = re.compile(app_regex, re.IGNORECASE) if app_regex else None
        title_pat = re.compile(title_regex, re.IGNORECASE) if title_regex else None

        def _matches_window(w: dict[str, Any]) -> bool:
            if window_id is not None and w.get("id") != window_id:
                return False
            if app_pat and not app_pat.search(str(w.get("app", ""))):
                return False
            if title_pat and not title_pat.search(str(w.get("title", ""))):
                return False
            if event == "dialog":
                subrole = str(w.get("subrole", ""))
                if subrole not in ("AXDialog", "AXSheet", "AXFloatingWindow", "AXSystemDialog"):
                    return False
            return True

        # Check immediate state for title-change / window-destroyed
        if event == "title-change":
            for w in (self.runner.query("query", "--windows") or []):
                if _matches_window(w):
                    return {"event": event, "matched": True, "immediate": True, "window": w}
        elif event == "window-destroyed" and window_id is not None:
            live_ids = {w.get("id") for w in (self.runner.query("query", "--windows") or [])}
            if window_id not in live_ids:
                return {"event": event, "matched": True, "immediate": True, "window_id": window_id}

        sig_label = f"{AGENT_SIGNAL_PREFIX}{uuid.uuid4().hex[:8]}"
        fd, log_path_str = tempfile.mkstemp(prefix="yabai-wm-sig-", suffix=".log")
        os.close(fd)
        log_path = Path(log_path_str)

        action = f"/bin/sh -c 'printf \"%s\\n\" \"${{YABAI_WINDOW_ID:-}}\" >> \"{log_path}\"'"
        add_args = ["signal", "--add", f"label={sig_label}", f"event={yabai_event}", f"action={action}"]
        if app_regex:
            add_args.append(f"app={app_regex}")
        if title_regex and event != "title-change":
            add_args.append(f"title={title_regex}")

        started = time.time()
        deadline = started + timeout_sec
        seen_lines = 0

        try:
            self.runner.run(*add_args)
            while time.time() <= deadline:
                if log_path.exists():
                    lines = [ln.strip() for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    if len(lines) > seen_lines:
                        new_ids = lines[seen_lines:]
                        seen_lines = len(lines)
                        for raw_id in new_ids:
                            if not raw_id.isdecimal():
                                continue
                            ev_wid = int(raw_id)
                            if event == "window-destroyed":
                                if window_id is None or ev_wid == window_id:
                                    return {
                                        "event": event,
                                        "matched": True,
                                        "elapsed_ms": int((time.time() - started) * 1000),
                                        "window_id": ev_wid,
                                    }
                                continue
                            try:
                                w = self.runner.query("query", "--windows", "--window", str(ev_wid))
                            except YabaiError:
                                continue
                            if isinstance(w, dict) and _matches_window(w):
                                return {
                                    "event": event,
                                    "matched": True,
                                    "elapsed_ms": int((time.time() - started) * 1000),
                                    "window": w,
                                }
                time.sleep(0.05)
        finally:
            try:
                self.runner.run("signal", "--remove", sig_label)
            except YabaiError:
                pass
            try:
                log_path.unlink(missing_ok=True)
            except OSError:
                pass

        raise YabaiError(f"timed out after {timeout_sec}s waiting for {event}")

    # ---- #3 Native Accessibility Tree & Semantic Actions (`yabai-ax`) ----

    def _require_ax_bin(self) -> str:
        if not self.ax_bin:
            raise YabaiError(
                "yabai-ax binary not found; compile ax_helper.swift with `swiftc -O ax_helper.swift -o yabai-ax`"
            )
        return self.ax_bin

    def ax_tree(
        self,
        target: str,
        interactive_only: bool = False,
        max_depth: int = 6,
        max_nodes: int = 300,
        query: str | None = None,
        compact: bool = False,
        prime_ax: bool = False,
        strict: bool = False,
    ) -> dict[str, Any]:
        ax_bin = self._require_ax_bin()
        info = self.inspect_window(target, strict=strict)
        win = info["window"]
        cmd = [
            ax_bin, "tree",
            "--pid", str(win["pid"]),
            "--window-id", str(win["id"]),
            "--max-depth", str(max_depth),
            "--max-nodes", str(max_nodes),
        ]
        if interactive_only:
            cmd.append("--interactive-only")
        if prime_ax:
            cmd.append("--prime-ax")
        if strict:
            cmd.append("--strict")
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=8.0, check=False)
        if proc.returncode != 0:
            raise YabaiError(f"yaya-ax tree failed: {proc.stdout.strip() or proc.stderr.strip()}")
        data = json.loads(proc.stdout)
        data["app"] = win["app"]
        data["space"] = win["space"]
        if query:
            pat = re.compile(query, re.IGNORECASE)
            nodes = [
                n for n in data.get("nodes", [])
                if any(
                    pat.search(str(n.get(k, "")))
                    for k in ("role", "subrole", "title", "description", "identifier", "value")
                )
            ]
            data["nodes"] = nodes
            data["node_count"] = len(nodes)
        if compact:
            return compact_ax_tree(data)
        return data

    def _record_macro_step_if_active(self, window_id: int, step: dict[str, Any]) -> None:
        if not self.store.macro_session_path.exists():
            return
        try:
            sess = json.loads(self.store.macro_session_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if int(sess.get("window_id", -1)) != int(window_id):
            return
        sess.setdefault("steps", []).append(step)
        StateStore._atomic_write_json(self.store.macro_session_path, sess)

    def ax_action(
        self,
        target: str,
        role: str | None = None,
        title_regex: str | None = None,
        identifier: str | None = None,
        action: str = "AXPress",
        value: str | None = None,
        index: int = 0,
        *,
        prime_ax: bool = False,
        confirm_destructive: bool = False,
        strict: bool = False,
    ) -> dict[str, Any]:
        ax_bin = self._require_ax_bin()
        info = self.inspect_window(target, strict=strict)
        win = info["window"]
        policy = self.get_policy()
        identity = self.toolkit_info(str(win["id"]))
        elem_hint = {"title": title_regex or "", "identifier": identifier or "", "role": role or ""}
        try:
            authorize_action(policy, identity, elem_hint, confirm_destructive=confirm_destructive)
        except YabaiError as exc:
            self._audit({"event": "policy.denied", "wid": win["id"], "app": win["app"], "reason": str(exc)})
            raise

        op_id = uuid.uuid4().hex[:10]
        self._audit({"event": "input.intent", "op_id": op_id, "wid": win["id"], "app": win["app"], "op": action, "tier": "ax"})

        cmd = [
            ax_bin, "action",
            "--pid", str(win["pid"]),
            "--window-id", str(win["id"]),
            "--action", action,
            "--index", str(index),
        ]
        if role:
            cmd += ["--role", role]
        if title_regex:
            cmd += ["--title", title_regex]
        if identifier:
            cmd += ["--identifier", identifier]
        if value is not None:
            cmd += ["--value", value]
        if prime_ax:
            cmd.append("--prime-ax")
        if strict:
            cmd.append("--strict")

        self.store.set_activity(
            f"{win['app']} · {action}",
            space=win["space"],
            window_id=win["id"],
            color="green",
        )
        self.flash_hud(f"Agent · {win['app']} ({action})", mode="border", target=str(win["id"]), color="green", duration=1.2)
        try:
            proc = subprocess.run(cmd, text=True, capture_output=True, timeout=8.0, check=False)
            if proc.returncode != 0:
                self._audit({"event": "input.result", "op_id": op_id, "wid": win["id"], "ok": False, "tier": "ax"})
                raise YabaiError(f"yaya-ax action failed: {proc.stdout.strip() or proc.stderr.strip()}")
            res = json.loads(proc.stdout)
            self._audit({"event": "input.result", "op_id": op_id, "wid": win["id"], "ok": bool(res.get("ok")), "tier": "ax"})
            if res.get("ok"):
                selector = {k: v for k, v in (("role", role), ("title", title_regex), ("identifier", identifier)) if v}
                if selector:
                    self._record_macro_step_if_active(win["id"], {"op": action, "selector": selector, "tier": "ax"})
            return res
        finally:
            self.store.clear_activity()

    def audit_tail(self, n: int = 20) -> list[dict[str, Any]]:
        """Read the last N records from the append-only audit journal."""
        if not self.store.audit_path.exists():
            return []
        lines = [ln for ln in self.store.audit_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        out = []
        for ln in lines[-max(1, n):]:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return out

    @staticmethod
    def _derive_auto_roi(frame: dict[str, Any], elem: dict[str, Any], x: float | None, y: float | None) -> str | None:
        w = max(1.0, float(frame.get("w", 0)))
        h = max(1.0, float(frame.get("h", 0)))
        if w <= 1.0 or h <= 1.0:
            return None
        pad = 16.0
        bbox = elem.get("bbox")
        if isinstance(bbox, list) and len(bbox) == 4:
            rx, ry, rw, rh = [float(v) for v in bbox]
        elif x is not None and y is not None:
            rx, ry, rw, rh = float(x) - 32.0, float(y) - 24.0, 64.0, 48.0
        else:
            return None
        x0 = max(0.0, rx - pad)
        y0 = max(0.0, ry - pad)
        x1 = min(w, rx + rw + pad)
        y1 = min(h, ry + rh + pad)
        if x1 - x0 < 4.0 or y1 - y0 < 4.0:
            return None
        return f"norm:{round(x0 / w, 4)},{round(y0 / h, 4)},{round((x1 - x0) / w, 4)},{round((y1 - y0) / h, 4)}"

    def input_action(
        self,
        target: str,
        op: str,
        *,
        tier: str = "auto",
        role: str | None = None,
        title_regex: str | None = None,
        identifier: str | None = None,
        value: str | None = None,
        index: int | None = None,
        snapshot: str | None = None,
        mark: int | None = None,
        find: str | None = None,
        x: float | None = None,
        y: float | None = None,
        to_x: float | None = None,
        to_y: float | None = None,
        steps: int | None = None,
        dx: int | None = None,
        dy: int | None = None,
        keycode: int | None = None,
        key_name: str | None = None,
        flags: str | None = None,
        foreground: bool = False,
        confirm_destructive: bool = False,
        prime_ax: bool = False,
        verify: bool = False,
        wait_ms: int = 250,
        expect: str | None = None,
    ) -> dict[str, Any]:
        """Unified closed-loop 4-tier input router (`ax` -> `window` -> `focusAssisted` -> explicit `global`)."""
        ax_ops = {"press", "showMenu", "setValue", "replaceSelection", "focus", "AXPress", "AXShowMenu", "AXConfirm"}
        native_ops = {"click", "doubleClick", "rightClick", "drag", "scroll", "key", "type"}
        if op not in ax_ops and op not in native_ops:
            raise YabaiError(f"unsupported input op: {op}")

        # Pre-action baseline capture when closed-loop verification is enabled
        info_pre = self.inspect_window(target, strict=True)
        win_pre = info_pre["window"]
        wid_pre = win_pre["id"]
        pid_pre = win_pre["pid"]

        baseline_ids: set[int] | None = None
        before_cap: dict[str, Any] | None = None
        before_ax: dict[str, Any] | None = None

        if verify:
            baseline_ids = {
                w["id"]
                for w in (self.runner.query("query", "--windows") or [])
                if w.get("pid") == pid_pre
            }
            before_cap = self.capture_window(str(wid_pre))
            if self.ax_bin:
                try:
                    before_ax = self.ax_tree(str(wid_pre), interactive_only=False, compact=False, prime_ax=prime_ax)
                except YabaiError:
                    before_ax = None

        if op in ax_ops and (find is not None or mark is not None):
            raise YabaiError("AX operations require --title, --role or --identifier instead of --find/--mark")
        if op in ax_ops:
            res = self.ax_action(
                target=str(wid_pre),
                role=role,
                title_regex=title_regex,
                identifier=identifier,
                action=op,
                value=value,
                index=0 if index is None else int(index),
                prime_ax=prime_ax,
                confirm_destructive=confirm_destructive,
                strict=True,
            )
            if verify and before_cap is not None and res.get("ok"):
                el = res.get("element") or {}
                ef = el.get("frame") if isinstance(el.get("frame"), dict) else None
                elem_box = {"bbox": [ef["rel_x"], ef["rel_y"], ef["w"], ef["h"]]} if ef and "rel_x" in ef else {}
                auto_roi = self._derive_auto_roi(win_pre["frame"], elem_box, None, None)
                ver = self.assert_changed(
                    str(wid_pre),
                    before_cap["path"],
                    wait_ms=wait_ms,
                    known_window_ids=baseline_ids,
                    roi=auto_roi,
                    before_ax=before_ax,
                    expect=expect,
                )
                res["verified"] = bool(ver.get("verified"))
                res["verification"] = ver
            return res

        ax_bin = self._require_ax_bin()
        win = win_pre
        wid = wid_pre
        frame = win["frame"]
        policy = self.get_policy()
        identity = self.toolkit_info(str(wid))

        resolved_elem: dict[str, Any] = {}
        eff_x, eff_y = x, y
        found_snapshot: str | None = snapshot
        if find:
            som_res = self.som(str(wid), ocr="accurate", prime_ax=prime_ax, query=find)
            found_snapshot = som_res.get("snapshot")
            matches = som_res.get("elements") or []
            if not matches:
                raise YabaiError(f"find_no_match: no SoM element matched /{find}/i in window {wid}")
            if len(matches) > 1 and index is None:
                cands = ", ".join(
                    f"[{e.get('id')}] {e.get('text') or e.get('role')}@{e.get('center_rel')}"
                    for e in matches[:6]
                )
                raise YabaiError(
                    f"find_ambiguous: {len(matches)} elements matched /{find}/i ({cands}); refine regex or pass --index"
                )
            pick = 0 if index is None else int(index)
            if pick < 0 or pick >= len(matches):
                raise YabaiError(f"find_index_out_of_range: index {pick} for {len(matches)} matches")
            resolved_elem = matches[pick]
            eff_x, eff_y = float(resolved_elem["center_rel"][0]), float(resolved_elem["center_rel"][1])
        elif mark is not None:
            if not snapshot:
                raise YabaiError("snapshot ID required when using --mark")
            manifest = self.store.load_som_manifest(snapshot)
            if int(manifest.get("window_id", -1)) != int(wid) or int(manifest.get("pid", -1)) != int(win["pid"]):
                raise YabaiError("stale_som_snapshot: snapshot belongs to a different window/process")
            m_frame = manifest.get("frame") or {}
            if any(abs(float(m_frame.get(k, 0)) - float(frame[k])) > 4.0 for k in ("x", "y", "w", "h")):
                raise YabaiError("stale_som_snapshot: window moved or resized since SoM capture; re-ground")
            hit = next((e for e in manifest.get("elements", []) if int(e.get("id", -1)) == int(mark)), None)
            if hit is None:
                raise YabaiError(f"SoM mark {mark} not found in snapshot {snapshot}")
            resolved_elem = hit
            eff_x, eff_y = float(hit["center_rel"][0]), float(hit["center_rel"][1])

        try:
            authorize_action(
                policy,
                identity,
                resolved_elem,
                confirm_destructive=confirm_destructive,
                foreground=foreground,
            )
        except YabaiError as exc:
            self._audit({"event": "policy.denied", "wid": wid, "app": win["app"], "reason": str(exc)})
            raise

        op_id = uuid.uuid4().hex[:10]
        self._audit({"event": "input.intent", "op_id": op_id, "wid": wid, "app": win["app"], "op": op, "tier": tier})

        cmd = [
            ax_bin, "input",
            "--pid", str(win["pid"]),
            "--window-id", str(wid),
            "--op", op,
            "--tier", tier,
            "--win-x", str(frame["x"]),
            "--win-y", str(frame["y"]),
            "--win-w", str(frame["w"]),
            "--win-h", str(frame["h"]),
        ]
        if eff_x is not None and eff_y is not None:
            cmd += ["--x", str(eff_x), "--y", str(eff_y)]
        if to_x is not None and to_y is not None:
            cmd += ["--to-x", str(to_x), "--to-y", str(to_y)]
        if steps is not None:
            cmd += ["--steps", str(int(steps))]
        if dx is not None:
            cmd += ["--dx", str(dx)]
        if dy is not None:
            cmd += ["--dy", str(dy)]
        if keycode is not None:
            cmd += ["--keycode", str(keycode)]
        if key_name:
            cmd += ["--key", key_name]
        if op == "type":
            if not value:
                raise YabaiError("--value / --text required for op=type")
            cmd += ["--text", value]
        if flags:
            cmd += ["--flags", flags]
        if foreground:
            cmd.append("--foreground")

        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=6.0, check=False)
        if proc.returncode != 0 or not proc.stdout.strip():
            self._audit({"event": "input.result", "op_id": op_id, "wid": wid, "ok": False, "tier": tier})
            raise YabaiError(f"yaya-ax input failed: {proc.stdout.strip() or proc.stderr.strip()}")
        res = json.loads(proc.stdout)
        if resolved_elem:
            res["matched"] = resolved_elem
            if found_snapshot:
                res["snapshot"] = found_snapshot

        if verify and before_cap is not None and res.get("ok"):
            auto_roi = self._derive_auto_roi(frame, resolved_elem, eff_x, eff_y)
            ver = self.assert_changed(
                str(wid),
                before_cap["path"],
                wait_ms=wait_ms,
                known_window_ids=baseline_ids,
                roi=auto_roi,
                before_ax=before_ax,
                expect=expect,
            )
            res["verified"] = bool(ver.get("verified"))
            res["verification"] = ver

        self._audit({
            "event": "input.result",
            "op_id": op_id,
            "wid": wid,
            "ok": bool(res.get("ok")),
            "verified": bool(res.get("verified", False)),
            "tier": res.get("delivery_method"),
            "dispatch_status": res.get("dispatch_status"),
        })
        if res.get("ok") and resolved_elem and resolved_elem.get("src") == "ocr":
            b = resolved_elem.get("bbox", [0, 0, 1, 1])
            w_pt = max(1.0, float(frame["w"]))
            h_pt = max(1.0, float(frame["h"]))
            self._record_macro_step_if_active(
                wid,
                {
                    "op": op,
                    "selector": {
                        "src": "ocr",
                        "text": resolved_elem.get("text", ""),
                        "bbox_norm": [round(b[0] / w_pt, 4), round(b[1] / h_pt, 4), round(b[2] / w_pt, 4), round(b[3] / h_pt, 4)],
                    },
                    "tier": res.get("delivery_method") or tier,
                },
            )
        return res

    # ---- Track 3: Experimental Virtual Display Holder (`sandbox vdisplay-*`) ----

    def _read_vdisplays(self) -> dict[str, dict[str, Any]]:
        if not self.store.vdisplays_path.exists():
            return {}
        try:
            data = json.loads(self.store.vdisplays_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def vdisplay_start(self, lease_id: str, width: int = 1280, height: int = 720) -> dict[str, Any]:
        policy = self.get_policy()
        if not policy.get("allow_virtual_display", False):
            raise YabaiError(
                "policy_virtual_display_disabled: experimental CGVirtualDisplay is disabled by default "
                "(set allow_virtual_display=true in ~/.config/yaya/policy.json)"
            )
        ax_bin = self._require_ax_bin()
        leases = self.store.read_leases()
        if lease_id not in leases:
            raise YabaiError(f"unknown lease_id: {lease_id}")
        ready_file = self.store.root / f"vdisp-{_slugify(lease_id)}.ready.json"
        ready_file.unlink(missing_ok=True)
        serial = (abs(hash(lease_id)) % 9000) + 1000
        proc = subprocess.Popen(
            [
                ax_bin, "vdisplay",
                "--serial", str(serial),
                "--width", str(width),
                "--height", str(height),
                "--ready-file", str(ready_file),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.time() + 4.0
        while time.time() <= deadline:
            if ready_file.exists():
                rec = json.loads(ready_file.read_text(encoding="utf-8"))
                rec["lease_id"] = lease_id
                rec["holder_pid"] = proc.pid
                vds = self._read_vdisplays()
                vds[lease_id] = rec
                StateStore._atomic_write_json(self.store.vdisplays_path, vds)
                self._audit({"event": "vdisplay.start", "lease_id": lease_id, "display_id": rec.get("display_id"), "pid": proc.pid})
                return rec
            if proc.poll() is not None:
                raise YabaiError(f"vdisplay holder exited early (rc={proc.returncode})")
            time.sleep(0.1)
        proc.terminate()
        raise YabaiError("vdisplay startup timed out")

    def vdisplay_status(self, lease_id: str | None = None) -> dict[str, Any]:
        vds = self._read_vdisplays()
        probe = {}
        if self.ax_bin:
            proc = subprocess.run([self.ax_bin, "vdisplay", "--probe"], text=True, capture_output=True, timeout=3.0, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                probe = json.loads(proc.stdout)
        items = {}
        for lid, rec in vds.items():
            if lease_id and lid != lease_id:
                continue
            items[lid] = {**rec, "alive": _pid_alive(rec.get("holder_pid"))}
        return {"policy_enabled": bool(self.get_policy().get("allow_virtual_display", False)), "probe": probe, "holders": items}

    def vdisplay_stop(self, lease_id: str) -> dict[str, Any]:
        vds = self._read_vdisplays()
        rec = vds.pop(lease_id, None)
        if rec is None:
            return {"lease_id": lease_id, "stopped": False, "reason": "not_running"}
        pid = rec.get("holder_pid")
        if pid and _pid_alive(pid):
            try:
                os.kill(int(pid), signal.SIGTERM)
            except OSError:
                pass
        StateStore._atomic_write_json(self.store.vdisplays_path, vds)
        self._audit({"event": "vdisplay.stop", "lease_id": lease_id, "pid": pid})
        return {"lease_id": lease_id, "stopped": True, "pid": pid}

    # ---- Track 5: Deterministic UI Macros (`yaya macro record|list|replay`) ----

    def macro_record(self, name: str, target: str | None = None, stop: bool = False) -> dict[str, Any]:
        if stop:
            if not self.store.macro_session_path.exists():
                raise YabaiError("no active macro recording session")
            sess = json.loads(self.store.macro_session_path.read_text(encoding="utf-8"))
            self.store.macro_session_path.unlink(missing_ok=True)
            macro_name = name or sess["name"]
            payload = {
                "version": 1,
                "name": macro_name,
                "bundle_id": sess.get("bundle_id", ""),
                "app": sess.get("app", ""),
                "steps": sess.get("steps", []),
            }
            path, digest = self.store.save_macro(macro_name, payload)
            return {"name": macro_name, "path": str(path), "steps": len(payload["steps"]), "sha256": digest}

        if not target:
            raise YabaiError("--target required to start macro recording")
        info = self.inspect_window(target, strict=True)
        win = info["window"]
        ident = self.toolkit_info(str(win["id"]))
        sess = {
            "name": name,
            "window_id": win["id"],
            "app": win["app"],
            "bundle_id": ident.get("bundle_id", ""),
            "started_at": time.time(),
            "steps": [],
        }
        StateStore._atomic_write_json(self.store.macro_session_path, sess)
        return {"recording": True, "name": name, "window_id": win["id"], "bundle_id": sess["bundle_id"]}

    def macro_list(self) -> list[dict[str, Any]]:
        return self.store.list_macros()

    def macro_replay(
        self,
        name: str,
        target: str,
        *,
        review_sha256: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        macro, digest = self.store.load_macro_with_hash(name)
        if not dry_run:
            if not review_sha256:
                raise YabaiError(
                    f"macro_review_required: inspect {self.store.macro_path(name)} and pass --review-sha256 {digest}"
                )
            if review_sha256.strip().lower() != digest.lower():
                raise YabaiError(f"macro_hash_mismatch: expected {digest}, got {review_sha256}")

        info = self.inspect_window(target, strict=True)
        win = info["window"]
        wid = win["id"]
        ident = self.toolkit_info(str(wid))
        expected_bundle = str(macro.get("bundle_id") or "")
        actual_bundle = str(ident.get("bundle_id") or "")
        if expected_bundle and actual_bundle and expected_bundle.casefold() != actual_bundle.casefold():
            raise YabaiError(f"macro_bundle_mismatch: macro expects '{expected_bundle}', target is '{actual_bundle}'")

        policy = self.get_policy()
        steps = macro.get("steps", [])
        results = []
        for idx, step in enumerate(steps):
            sel = step.get("selector") or {}
            op = str(step.get("op", ""))
            tier = str(step.get("tier", "ax"))
            # Policy is always re-enforced at replay time; destructive confirmation is never persisted
            authorize_action(policy, ident, sel, confirm_destructive=False, foreground=False)
            if dry_run:
                results.append({"step": idx, "op": op, "selector": sel, "tier": tier, "dry_run": True})
                continue
            if sel.get("src") == "ocr":
                som_res = self.som(str(wid), ocr="fast")
                needle = str(sel.get("text", "")).casefold()
                matches = [e for e in som_res.get("elements", []) if str(e.get("text", "")).casefold() == needle]
                if len(matches) != 1:
                    raise YabaiError(f"macro_step_{idx}_ambiguous_ocr: expected 1 match for '{needle}', got {len(matches)}")
                step_res = self.input_action(
                    str(wid),
                    op,
                    tier=tier,
                    snapshot=som_res["snapshot"],
                    mark=int(matches[0]["id"]),
                )
            else:
                step_res = self.input_action(
                    str(wid),
                    op,
                    tier="ax",
                    role=sel.get("role"),
                    title_regex=sel.get("title"),
                    identifier=sel.get("identifier"),
                    value=step.get("value"),
                )
            if not step_res.get("ok"):
                raise YabaiError(f"macro_step_{idx}_failed: {step_res}")
            results.append({"step": idx, "op": op, "ok": True, "delivery_method": step_res.get("delivery_method", tier)})

        self._audit({"event": "macro.replay", "name": name, "wid": wid, "dry_run": dry_run, "steps": len(results)})
        return {"name": name, "sha256": digest, "window_id": wid, "dry_run": dry_run, "results": results}

    # ---- Isolated Agent Sandbox Leases ----

    def _space_occupied(self, space):
        # Sticky overlays appear in every Space's window list. Only disregard
        # known sticky IDs. Unknown IDs still block adoption or destruction.
        windows = self.runner.query("query", "--windows")
        sticky = {w["id"] for w in windows if w.get("is-sticky")}
        return bool(set(space.get("windows", [])) - sticky) or any(
            w["id"] not in sticky and w.get("space") == space["index"] for w in windows
        )

    @serialized_lifecycle
    def sandbox_acquire(
        self,
        owner: str,
        display: int | None = None,
        layout: str = "float",
        label: str | None = None,
        pid: int | None = None,
        ttl_sec: int = 3600,
        create_if_needed: bool = True,
    ) -> dict[str, Any]:
        if layout not in ("float", "bsp", "stack"):
            raise YabaiError(f"unsupported layout: {layout}")

        self.wait_until_safe()
        scene = self.build_scene()
        candidates = [
            s for s in scene["spaces"]
            if s["eligible_for_sandbox"] and (display is None or s["display"] == display)
        ]

        created = False
        chosen: dict[str, Any] | None = candidates[0] if candidates else None

        if chosen is None:
            if not create_if_needed:
                raise YabaiError("no eligible empty non-visible space available and --no-create was set")
            if not self.get_policy()["allow_space_create_destroy"]:
                raise YabaiError("space_creation_disabled_by_policy: no eligible hidden Space to reuse")
            before_uuids = {s["uuid"] for s in scene["spaces"] if s.get("uuid")}
            create_args = ["space", "--create"]
            if display is not None:
                create_args.append(str(display))
            self.runner.run(*create_args)
            after_spaces = self.runner.query("query", "--spaces") or []
            new_spaces = [
                s for s in after_spaces
                if s.get("uuid") and s["uuid"] not in before_uuids
            ]
            if not new_spaces:
                raise YabaiError(
                    "yabai -m space --create exited 0 but no new Space UUID appeared "
                    "(check yabai scripting addition with `sudo -n yabai --load-sa`)"
                )
            if len(new_spaces) != 1:
                raise YabaiError("ambiguous new Space ownership")
            new_space = new_spaces[0]
            chosen = {
                "index": int(new_space["index"]),
                "id": new_space.get("id"),
                "uuid": new_space["uuid"],
                "display": int(new_space.get("display", display or 1)),
            }
            created = True

        space_index = int(chosen["index"])
        space_uuid = chosen["uuid"]

        live = self._resolve_lease_space({"space_uuid": space_uuid})
        space_index = int(live["index"])
        if live.get("is-visible") or self._space_occupied(live):
            raise YabaiError("candidate Space is no longer hidden and empty")
        if live.get("type") != layout:
            self.runner.run("space", str(space_index), "--layout", layout)
        if label:
            self.runner.run("space", str(space_index), "--label", label)

        lease_id = f"lease-{_slugify(owner)}-{uuid.uuid4().hex[:6]}"
        now = int(time.time())
        record = {
            "lease_id": lease_id,
            "owner": owner,
            "pid": pid or os.getppid(),
            "space_index": space_index,
            "space_uuid": space_uuid,
            "display": chosen["display"],
            "layout": layout,
            "label": label or "",
            "created_space": created,
            "created_at": now,
            "expires_at": now + ttl_sec,
            "rules": [],
            "owned_windows": [],
            "launched_apps": [],
            "launched_pids": [],
        }

        def _insert(leases: dict[str, dict[str, Any]]) -> None:
            leases[lease_id] = record

        self.store.mutate_leases(_insert)
        notify_sketchybar_sandbox()
        self.flash_hud(f"Sandbox leased · {owner} (sp#{space_index})", mode="banner", color="peach", duration=1.2)
        return record

    def _resolve_lease_space(self, lease: dict[str, Any]) -> dict[str, Any]:
        spaces = self.runner.query("query", "--spaces") or []
        suuid = lease.get("space_uuid")
        for s in spaces:
            if suuid and s.get("uuid") == suuid:
                return s
        raise YabaiError(f"leased space UUID {suuid} no longer exists in yabai")

    @serialized_lifecycle
    def sandbox_launch(
        self,
        lease_id: str,
        app: str,
        title_regex: str | None = None,
        manage: str = "off",
        sub_layer: str = "below",
        grid: str | None = None,
        wait_sec: float = 10.0,
        one_shot: bool = False,
        command: list[str] | None = None,
    ) -> dict[str, Any]:
        leases = self.store.read_leases()
        if lease_id not in leases:
            raise YabaiError(f"unknown lease_id: {lease_id}")
        self.wait_until_safe()
        lease = leases[lease_id]
        if lease.get("expires_at", float("inf")) <= time.time():
            raise YabaiError("expired lease")
        space = self._resolve_lease_space(lease)
        if space.get("is-visible"):
            raise YabaiError("leased Space is visible")
        space_index = int(space["index"])

        self.store.set_activity(f"launching {app}", owner=lease.get("owner", ""), space=space_index, color="blue")

        rule_label = f"{AGENT_RULE_PREFIX}{_slugify(lease_id)}-{_slugify(app)}"
        app_regex = f"^{re.escape(app)}$"

        self._remove_rule_if_exists(rule_label)

        rule_args = [
            "rule", "--add",
            f"label={rule_label}",
            f"app={app_regex}",
            f"space={space_index}",
            f"manage={manage}",
            f"sub-layer={sub_layer}",
        ]
        if title_regex:
            rule_args.append(f"title={title_regex}")
        if grid:
            rule_args.append(f"grid={grid}")
        self.runner.run(*rule_args)

        try:
            if not one_shot:
                def _track_rule(all_leases: dict[str, dict[str, Any]]) -> None:
                    if lease_id in all_leases:
                        rules = all_leases[lease_id].setdefault("rules", [])
                        if rule_label not in rules:
                            rules.append(rule_label)
                self.store.mutate_leases(_track_rule)

            before_windows = self.runner.query("query", "--windows") or []
            before_ids = {w.get("id") for w in before_windows if w.get("app") == app}
            app_had_user_windows = any(
                w.get("app") == app and int(w.get("space", -1)) != space_index
                for w in before_windows
            )

            if command:
                child = subprocess.Popen(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            else:
                subprocess.Popen(
                    ["open", "-g", "-a", app],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )

            deadline = time.time() + wait_sec
            found_window: dict[str, Any] | None = None
            title_pat = re.compile(title_regex) if title_regex else None

            while time.time() <= deadline:
                windows = self.runner.query("query", "--windows") or []
                for w in windows:
                    if w.get("app") != app:
                        continue
                    if title_pat and not title_pat.search(w.get("title", "")):
                        continue
                    if command and w.get("pid") != child.pid:
                        continue
                    if w.get("id") in before_ids:
                        continue
                    if int(w.get("space", -1)) != space_index:
                        # Rules can miss late window creation. Only move our
                        # direct child, never a matching user application.
                        if not command or child.poll() is not None or w.get("is-sticky"):
                            continue
                        current = self._resolve_lease_space(lease)
                        if current["index"] != space_index or current.get("is-visible"):
                            raise YabaiError("launch destination changed")
                        self.runner.run("window", str(w["id"]), "--space", str(space_index))
                        continue
                    found_window = w
                    break
                if found_window is not None:
                    break
                time.sleep(0.2)
        finally:
            self.store.clear_activity()
            if one_shot:
                self._remove_rule_if_exists(rule_label)

        if found_window is None:
            raise YabaiError(
                f"launched '{app}' but no matching window appeared within {wait_sec}s"
            )

        # A pre-existing application can open unrelated windows during launch.
        # Only claim a new process on the leased Space.
        launched_pid = found_window.get("pid")
        def _track_launch(all_leases: dict[str, dict[str, Any]]) -> None:
            rec = all_leases.get(lease_id)
            if not rec:
                return
            if launched_pid and (command or not app_had_user_windows) and not any(
                w.get("pid") == launched_pid for w in before_windows
            ):
                rec.setdefault("owned_windows", []).append({
                    "id": found_window["id"], "pid": launched_pid, "app": app,
                })
                apps_list = rec.setdefault("launched_apps", [])
                if app not in apps_list:
                    apps_list.append(app)
                pids_list = rec.setdefault("launched_pids", [])
                if launched_pid and launched_pid not in pids_list:
                    pids_list.append(launched_pid)
        self.store.mutate_leases(_track_launch)
        self.flash_hud(f"{lease.get('owner', 'Agent')} · {app} on sp#{space_index}", mode="banner", color="blue", duration=1.2)

        return {
            "lease_id": lease_id,
            "space_index": space_index,
            "space_uuid": lease["space_uuid"],
            "rule_label": rule_label,
            "rule_kept": not one_shot,
            "window": {
                "id": found_window.get("id"),
                "pid": found_window.get("pid"),
                "app": found_window.get("app"),
                "title": found_window.get("title", ""),
                "space": found_window.get("space"),
                "frame": Rect.from_frame(found_window.get("frame")).to_dict(),
            },
            "computer_use_target": {
                "scope": "app",
                "pid": found_window.get("pid"),
                "app": found_window.get("app"),
                "window_id": found_window.get("id"),
                "space": found_window.get("space"),
            },
        }

    @serialized_lifecycle
    def sandbox_release(
        self,
        lease_id: str,
        destroy_space: bool = False,
        close_windows: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        leases = self.store.read_leases()
        if lease_id not in leases:
            raise YabaiError(f"unknown lease_id: {lease_id}")
        lease = leases[lease_id]
        actions: list[str] = []
        keep_space = bool(destroy_space and lease.get("created_space")
                          and not self.get_policy()["allow_space_create_destroy"])

        for label in lease.get("rules", []):
            actions.append(f"rule --remove {label}")
            if not dry_run:
                self._remove_rule_if_exists(label)

        if not dry_run:
            self.wait_until_safe()
        spaces = self.runner.query("query", "--spaces")
        space = next((s for s in spaces if s.get("uuid") == lease["space_uuid"]), None)
        pending = False
        if space is not None:
            sp_idx = int(space["index"])
            def residents():
                return [w for w in self.runner.query("query", "--windows")
                        if w.get("space") == sp_idx and not w.get("is-sticky")]

            def identity(w):
                return (w["id"], w.get("pid"), w.get("app"))

            owned = {identity(w) for w in lease.get("owned_windows", []) if w.get("pid")}
            remaining = residents()
            if close_windows:
                for w in remaining:
                    if identity(w) not in owned:
                        actions.append(f"preserve unowned window {w['id']}")
                        continue
                    actions.append(f"window {w['id']} --close")
                    if not dry_run:
                        current = self._resolve_lease_space(lease)
                        if current["index"] != sp_idx or current.get("is-visible"):
                            raise YabaiError("leased Space moved or became visible during cleanup")
                        if identity(w) in {identity(v) for v in residents()}:
                            self.runner.run("window", str(w["id"]), "--close")
                if dry_run:
                    remaining = [w for w in remaining if identity(w) not in owned]
                else:
                    deadline = time.monotonic() + 1.5
                    remaining = residents()
                    while any(identity(w) in owned for w in remaining) and time.monotonic() < deadline:
                        time.sleep(0.1)
                        remaining = residents()
                pending = bool(remaining)

            if keep_space:
                actions.append(f"preserve space {sp_idx} (space_destruction_disabled_by_policy)")
            elif destroy_space and lease.get("created_space"):
                current = self._resolve_lease_space(lease)
                if remaining or current.get("is-visible") or current["index"] != sp_idx:
                    pending = True
                    actions.append(f"skip space --destroy {sp_idx} (refusing to spill onto user space)")
                else:
                    actions.append(f"space {sp_idx} --destroy")
                    if not dry_run:
                        if self._space_occupied(current):
                            raise YabaiError("Space occupied during cleanup")
                        self.runner.run("space", str(sp_idx), "--destroy")
                        pending = any(s.get("uuid") == lease["space_uuid"]
                                      for s in self.runner.query("query", "--spaces"))

        if not dry_run and not pending:
            self.vdisplay_stop(lease_id)
            def _pop(all_leases: dict[str, dict[str, Any]]) -> None:
                all_leases.pop(lease_id, None)
            self.store.mutate_leases(_pop)
            self._audit({"event": "lease.release", "lease_id": lease_id})
            notify_sketchybar_sandbox()

        return {
            "lease_id": lease_id,
            "dry_run": dry_run,
            "actions": actions,
            "cleanup_pending": pending,
        }

    def sandbox_list(self) -> list[dict[str, Any]]:
        leases = self.store.read_leases()
        spaces = self.runner.query("query", "--spaces") or []
        by_uuid = {s.get("uuid"): s for s in spaces if s.get("uuid")}
        now = time.time()
        out = []
        for lid, rec in sorted(leases.items()):
            live_space = by_uuid.get(rec.get("space_uuid"))
            expired = bool(rec.get("expires_at") and now > float(rec["expires_at"]))
            pid_alive = _pid_alive(rec.get("pid"))
            out.append({
                **rec,
                "live_space_index": live_space.get("index") if live_space else None,
                "space_exists": live_space is not None,
                "expired": expired,
                "pid_alive": pid_alive,
                "stale": expired or not pid_alive or live_space is None,
            })
        return out

    def sandbox_gc(self, dry_run: bool = False) -> dict[str, Any]:
        items = self.sandbox_list()
        removed = []
        pending = []
        for item in items:
            if item["stale"]:
                res = self.sandbox_release(
                    item["lease_id"],
                    destroy_space=item.get("created_space", False),
                    close_windows=False,
                    dry_run=dry_run,
                )
                (pending if res["cleanup_pending"] else removed).append(res)
        pruned_rules = self.prune_agent_rules(dry_run=dry_run)
        pruned_signals = self.prune_agent_signals(dry_run=dry_run)
        pruned_artifacts = self.store.prune_artifacts(dry_run=dry_run)
        if not dry_run:
            self.store.clear_activity()
            notify_sketchybar_sandbox()
        return {
            "dry_run": dry_run,
            "removed_leases": removed,
            "pending_leases": pending,
            "pruned_rules": pruned_rules["removed"],
            "pruned_signals": pruned_signals["removed"],
            "pruned_artifacts": pruned_artifacts,
        }

    def sandbox_reap_all(self, close_windows: bool = True, destroy_space: bool = True, dry_run: bool = False) -> dict[str, Any]:
        items = self.sandbox_list()
        released = []
        pending = []
        for item in items:
            result = self.sandbox_release(
                item["lease_id"], destroy_space=destroy_space,
                close_windows=close_windows, dry_run=dry_run,
            )
            (pending if result["cleanup_pending"] else released).append(result)
        pruned = self.prune_agent_rules(dry_run=dry_run)
        return {"dry_run": dry_run, "released": released, "pending": pending, "pruned_rules": pruned["removed"]}

    # ---- Declarative Layout Engine ----

    @staticmethod
    def compute_layout_frames(
        preset: str,
        count: int,
        usable: Rect,
        gap: float = 4.0,
        ratio: float = 0.5,
        width_frac: float = 0.75,
        height_frac: float = 0.80,
        corner: str = "bottom-right",
    ) -> list[Rect]:
        if count <= 0:
            return []
        ratio = max(0.2, min(0.8, ratio))
        width_frac = max(0.15, min(1.0, width_frac))
        height_frac = max(0.15, min(1.0, height_frac))

        if preset == "side-by-side":
            if count == 1:
                return [Rect(usable.x, usable.y, usable.w, usable.h)]
            if count == 2:
                w1 = (usable.w - gap) * ratio
                w2 = usable.w - gap - w1
                return [
                    Rect(usable.x, usable.y, w1, usable.h),
                    Rect(usable.x + w1 + gap, usable.y, w2, usable.h),
                ]
            col_w = (usable.w - gap * (count - 1)) / count
            return [
                Rect(usable.x + i * (col_w + gap), usable.y, col_w, usable.h)
                for i in range(count)
            ]

        if preset == "focus-and-stack":
            if count == 1:
                return [Rect(usable.x, usable.y, usable.w, usable.h)]
            left_w = (usable.w - gap) * ratio
            right_w = usable.w - gap - left_w
            right_x = usable.x + left_w + gap
            stack_n = count - 1
            tile_h = (usable.h - gap * (stack_n - 1)) / stack_n
            frames = [Rect(usable.x, usable.y, left_w, usable.h)]
            for i in range(stack_n):
                frames.append(Rect(right_x, usable.y + i * (tile_h + gap), right_w, tile_h))
            return frames

        if preset == "tri-pane":
            if count == 1:
                return [Rect(usable.x, usable.y, usable.w, usable.h)]
            if count == 2:
                return YabaiWM.compute_layout_frames("side-by-side", 2, usable, gap=gap, ratio=ratio)
            left_w = (usable.w - gap) * ratio
            right_w = usable.w - gap - left_w
            right_x = usable.x + left_w + gap
            top_h = (usable.h - gap) * 0.55
            bot_h = usable.h - gap - top_h
            frames = [
                Rect(usable.x, usable.y, left_w, usable.h),
                Rect(right_x, usable.y, right_w, top_h),
                Rect(right_x, usable.y + top_h + gap, right_w, bot_h),
            ]
            for extra in range(3, count):
                offset = (extra - 2) * 20.0
                frames.append(Rect(right_x + offset, usable.y + top_h + gap + offset, right_w - offset, bot_h - offset))
            return frames

        if preset == "grid":
            cols = math.ceil(math.sqrt(count))
            rows = math.ceil(count / cols)
            cell_w = (usable.w - gap * (cols - 1)) / cols
            cell_h = (usable.h - gap * (rows - 1)) / rows
            frames = []
            for idx in range(count):
                r = idx // cols
                c = idx % cols
                frames.append(Rect(
                    usable.x + c * (cell_w + gap),
                    usable.y + r * (cell_h + gap),
                    cell_w,
                    cell_h,
                ))
            return frames

        if preset == "center":
            w = usable.w * width_frac
            h = usable.h * height_frac
            x = usable.x + (usable.w - w) / 2.0
            y = usable.y + (usable.h - h) / 2.0
            return [Rect(x + i * 24.0, y + i * 24.0, w, h) for i in range(count)]

        if preset == "pip":
            w = usable.w * width_frac
            h = usable.h * height_frac
            pad = max(gap, 12.0)
            if corner == "top-left":
                x, y = usable.x + pad, usable.y + pad
            elif corner == "top-right":
                x, y = usable.x2 - w - pad, usable.y + pad
            elif corner == "bottom-left":
                x, y = usable.x + pad, usable.y2 - h - pad
            else:
                x, y = usable.x2 - w - pad, usable.y2 - h - pad
            return [Rect(x, y, w, h) for _ in range(count)]

        raise YabaiError(f"unknown layout preset: {preset}")

    def arrange(
        self,
        preset: str,
        space: int | None = None,
        lease_id: str | None = None,
        window_ids: list[int] | None = None,
        apps: list[str] | None = None,
        ratio: float = 0.5,
        width_frac: float = 0.75,
        height_frac: float = 0.80,
        corner: str = "bottom-right",
        allow_occupied: bool = False,
        dry_run: bool = False,
        verify: bool = True,
    ) -> dict[str, Any]:
        leases = self.store.read_leases()
        leased_space_index: int | None = None
        if lease_id:
            if lease_id not in leases:
                raise YabaiError(f"unknown lease_id: {lease_id}")
            leased_space_index = int(self._resolve_lease_space(leases[lease_id])["index"])
            space = leased_space_index

        scene = self.build_scene()
        if space is None:
            focused = [s for s in scene["spaces"] if s["has_focus"]]
            if not focused:
                raise YabaiError("could not determine focused space; pass --space or --lease")
            space = int(focused[0]["index"])

        sp_meta = next((s for s in scene["spaces"] if s["index"] == space), None)
        if sp_meta is None:
            raise YabaiError(f"space {space} not found")

        is_leased = sp_meta.get("lease") is not None or (leased_space_index == space)
        if not is_leased and sp_meta["window_count"] > 0 and not allow_occupied:
            raise YabaiError(
                f"refusing to rearrange non-leased occupied space {space} "
                f"({sp_meta['window_count']} window(s)); pass --allow-occupied or target a --lease"
            )

        if preset == "tile-bsp":
            cmds = [
                ["space", str(space), "--layout", "bsp"],
                ["space", str(space), "--balance"],
            ]
            if not dry_run:
                for cmd in cmds:
                    self.runner.run(*cmd)
            return {
                "preset": preset,
                "space": space,
                "dry_run": dry_run,
                "commands": cmds,
            }

        disp_meta = next((d for d in scene["displays"] if d["index"] == sp_meta["display"]), None)
        usable = Rect.from_frame(disp_meta["usable_frame"]) if disp_meta else Rect(0, 0, 1440, 900)
        gap = float(scene["metrics"].get("window_gap", 4.0))

        sp_windows = [
            w for w in scene["windows"]
            if w["space"] == space and not w["is_minimized"]
        ]
        if window_ids:
            id_order = {wid: idx for idx, wid in enumerate(window_ids)}
            sp_windows = sorted(
                [w for w in sp_windows if w["id"] in id_order],
                key=lambda w: id_order[w["id"]],
            )
        elif apps:
            app_lower = [a.lower() for a in apps]
            selected = []
            for a in app_lower:
                for w in sp_windows:
                    if w["app"].lower() == a and w not in selected:
                        selected.append(w)
            sp_windows = selected

        if not sp_windows:
            raise YabaiError(f"no matching windows on space {space} to arrange")

        frames = self.compute_layout_frames(
            preset=preset,
            count=len(sp_windows),
            usable=usable,
            gap=gap,
            ratio=ratio,
            width_frac=width_frac,
            height_frac=height_frac,
            corner=corner,
        )

        plan = []
        commands: list[list[str]] = []
        for win, target_rect in zip(sp_windows, frames):
            wid = str(win["id"])
            win_cmds: list[list[str]] = []
            if not win["is_floating"]:
                win_cmds.append(["window", wid, "--toggle", "float"])
            win_cmds.append(["window", wid, "--move", f"abs:{int(round(target_rect.x))}:{int(round(target_rect.y))}"])
            win_cmds.append(["window", wid, "--resize", f"abs:{int(round(target_rect.w))}:{int(round(target_rect.h))}"])
            if preset == "pip":
                win_cmds.append(["window", wid, "--sub-layer", "above"])
            commands.extend(win_cmds)
            plan.append({
                "window_id": win["id"],
                "app": win["app"],
                "title": win["title"],
                "target_frame": target_rect.to_dict(),
                "commands": win_cmds,
            })

        if not dry_run:
            for cmd in commands:
                self.runner.run(*cmd)

        verified = None
        if not dry_run and verify:
            live = {
                w["id"]: Rect.from_frame(w.get("frame")).to_dict()
                for w in (self.runner.query("query", "--windows") or [])
            }
            verified = [
                {
                    "window_id": item["window_id"],
                    "target": item["target_frame"],
                    "actual": live.get(item["window_id"]),
                }
                for item in plan
            ]

        return {
            "preset": preset,
            "space": space,
            "usable_frame": usable.to_dict(),
            "dry_run": dry_run,
            "plan": plan,
            "verified": verified,
        }

    # ---- #4 Named Workflow "Vibe" Profiles (`profile`) ----

    def profile_save(
        self,
        name: str,
        space: int | None = None,
        preset: str = "side-by-side",
        ratio: float = 0.55,
        description: str = "",
    ) -> dict[str, Any]:
        scene = self.build_scene()
        if space is None:
            focused = [s for s in scene["spaces"] if s["has_focus"]]
            if not focused:
                raise YabaiError("could not determine focused space; pass --space")
            space = int(focused[0]["index"])
        sp_windows = [
            w for w in scene["windows"]
            if w["space"] == space and not w["is_minimized"]
        ]
        apps_spec = []
        seen_apps = set()
        for w in sp_windows:
            if w["app"] in seen_apps:
                continue
            seen_apps.add(w["app"])
            apps_spec.append({
                "app": w["app"],
                "launch_if_missing": False,
                "sub_layer": w["sub_layer"],
            })
        payload = {
            "name": name,
            "description": description or f"Saved from space {space}",
            "space": "focused",
            "layout_preset": preset,
            "ratio": ratio,
            "apps": apps_spec,
        }
        path = self.store.save_profile(name, payload)
        return {"name": name, "path": str(path), "profile": payload}

    def profile_apply(
        self,
        name: str,
        space: int | None = None,
        dry_run: bool = False,
        save_undo_snapshot: bool = True,
    ) -> dict[str, Any]:
        profile = self.store.load_profile(name)
        scene = self.build_scene()
        if space is None:
            p_space = profile.get("space", "focused")
            if isinstance(p_space, int):
                space = p_space
            else:
                focused = [s for s in scene["spaces"] if s["has_focus"]]
                if not focused:
                    raise YabaiError("could not determine focused space; pass --space")
                space = int(focused[0]["index"])

        undo_name = f"_pre_profile_{_slugify(name)}"
        if save_undo_snapshot and not dry_run:
            self.snapshot_save(undo_name)

        live_windows = self.runner.query("query", "--windows") or []
        placed_ids: list[int] = []
        actions: list[str] = []

        for spec in profile.get("apps", []):
            app_name = spec["app"]
            sub_layer = spec.get("sub_layer", "below")
            launch_missing = bool(spec.get("launch_if_missing", False))
            matches = [w for w in live_windows if w.get("app", "").lower() == app_name.lower() and not w.get("is-minimized")]

            if not matches and launch_missing:
                actions.append(f"launch app '{app_name}' (background)")
                if not dry_run:
                    subprocess.Popen(
                        ["open", "-g", "-a", app_name],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    deadline = time.time() + 6.0
                    while time.time() <= deadline:
                        live_windows = self.runner.query("query", "--windows") or []
                        matches = [w for w in live_windows if w.get("app", "").lower() == app_name.lower()]
                        if matches:
                            break
                        time.sleep(0.25)

            if not matches:
                actions.append(f"skip '{app_name}' (not open)")
                continue

            win = matches[0]
            wid = int(win["id"])
            placed_ids.append(wid)
            if int(win.get("space", -1)) != space:
                actions.append(f"window {wid} ({app_name}) -> space {space}")
                if not dry_run:
                    self.runner.run("window", str(wid), "--space", str(space))
            if sub_layer and win.get("sub-layer") != sub_layer:
                actions.append(f"window {wid} ({app_name}) --sub-layer {sub_layer}")
                if not dry_run:
                    self.runner.run("window", str(wid), "--sub-layer", sub_layer)

        arranged = None
        preset = profile.get("layout_preset", "side-by-side")
        if placed_ids:
            arranged = self.arrange(
                preset=preset,
                space=space,
                window_ids=placed_ids if not dry_run else None,
                apps=[spec["app"] for spec in profile.get("apps", [])] if dry_run else None,
                ratio=float(profile.get("ratio", 0.55)),
                allow_occupied=True,
                dry_run=dry_run,
            )

        return {
            "profile": name,
            "space": space,
            "dry_run": dry_run,
            "undo_snapshot": undo_name if (save_undo_snapshot and not dry_run) else None,
            "placed_window_ids": placed_ids,
            "actions": actions,
            "arranged": arranged,
        }

    def profile_undo(self, name: str, dry_run: bool = False) -> dict[str, Any]:
        return self.snapshot_restore(f"_pre_profile_{_slugify(name)}", dry_run=dry_run)

    # ---- Workspace Snapshots & Rollback ----

    def snapshot_save(self, name: str, space_filter: int | None = None) -> dict[str, Any]:
        scene = self.build_scene(space_filter=space_filter)
        space_uuid_by_index = {s["index"]: s["uuid"] for s in scene["spaces"]}
        payload = {
            "name": name,
            "saved_at": int(time.time()),
            "space_filter": space_filter,
            "spaces": [
                {
                    "index": s["index"],
                    "uuid": s["uuid"],
                    "display": s["display"],
                    "type": s["type"],
                    "label": s["label"],
                }
                for s in scene["spaces"]
            ],
            "windows": [
                {
                    "id": w["id"],
                    "pid": w["pid"],
                    "app": w["app"],
                    "title": w["title"],
                    "space": w["space"],
                    "space_uuid": space_uuid_by_index.get(w["space"], ""),
                    "frame": w["frame"],
                    "is_floating": w["is_floating"],
                    "sub_layer": w["sub_layer"],
                    "is_minimized": w["is_minimized"],
                }
                for w in scene["windows"]
            ],
        }
        path = self.store.save_snapshot(name, payload)
        return {
            "name": name,
            "path": str(path),
            "spaces": len(payload["spaces"]),
            "windows": len(payload["windows"]),
        }

    def snapshot_diff(self, name: str) -> dict[str, Any]:
        snap = self.store.load_snapshot(name)
        scene = self.build_scene(space_filter=snap.get("space_filter"))
        live_by_id = {w["id"]: w for w in scene["windows"]}
        snap_by_id = {w["id"]: w for w in snap.get("windows", [])}
        live_space_uuid = {s["index"]: s["uuid"] for s in scene["spaces"]}

        moved = []
        resized = []
        missing = []
        added = []

        for wid, sw in snap_by_id.items():
            lw = live_by_id.get(wid)
            if not lw:
                missing.append({"id": wid, "app": sw["app"], "title": sw["title"]})
                continue
            live_suuid = live_space_uuid.get(lw["space"], "")
            if sw.get("space_uuid") and live_suuid != sw["space_uuid"]:
                moved.append({
                    "id": wid,
                    "app": sw["app"],
                    "from_space": sw["space"],
                    "to_space": lw["space"],
                })
            sf, lf = sw["frame"], lw["frame"]
            if any(abs(sf[k] - lf[k]) > 4.0 for k in ("x", "y", "w", "h")):
                resized.append({
                    "id": wid,
                    "app": sw["app"],
                    "from_frame": sf,
                    "to_frame": lf,
                })

        for wid, lw in live_by_id.items():
            if wid not in snap_by_id:
                added.append({"id": wid, "app": lw["app"], "title": lw["title"], "space": lw["space"]})

        return {
            "name": name,
            "drifted": bool(moved or resized or missing or added),
            "moved": moved,
            "resized": resized,
            "missing": missing,
            "added": added,
        }

    def snapshot_restore(self, name: str, dry_run: bool = False) -> dict[str, Any]:
        snap = self.store.load_snapshot(name)
        live_spaces = self.runner.query("query", "--spaces") or []
        live_windows = {w["id"]: w for w in (self.runner.query("query", "--windows") or [])}
        index_by_uuid = {s.get("uuid"): int(s["index"]) for s in live_spaces if s.get("uuid")}
        live_indices = {int(s["index"]) for s in live_spaces}

        commands: list[list[str]] = []
        skipped: list[str] = []

        for sp in snap.get("spaces", []):
            target_idx = index_by_uuid.get(sp.get("uuid")) or (
                int(sp["index"]) if int(sp["index"]) in live_indices else None
            )
            if target_idx is None:
                skipped.append(f"space {sp['index']} ({sp.get('uuid', '')}) missing")
                continue
            commands.append(["space", str(target_idx), "--layout", sp["type"]])

        for sw in snap.get("windows", []):
            wid = sw["id"]
            lw = live_windows.get(wid)
            if not lw:
                skipped.append(f"window {wid} ({sw['app']}) no longer open")
                continue
            target_space = index_by_uuid.get(sw.get("space_uuid")) or (
                int(sw["space"]) if int(sw["space"]) in live_indices else None
            )
            if target_space is not None and int(lw.get("space", -1)) != target_space:
                commands.append(["window", str(wid), "--space", str(target_space)])
            if bool(lw.get("is-floating")) != bool(sw["is_floating"]):
                commands.append(["window", str(wid), "--toggle", "float"])
            if sw.get("sub_layer") and lw.get("sub-layer") != sw["sub_layer"]:
                commands.append(["window", str(wid), "--sub-layer", sw["sub_layer"]])
            if sw["is_floating"]:
                f = sw["frame"]
                commands.append(["window", str(wid), "--move", f"abs:{int(round(f['x']))}:{int(round(f['y']))}"])
                commands.append(["window", str(wid), "--resize", f"abs:{int(round(f['w']))}:{int(round(f['h']))}"])

        applied = 0
        errors = []
        if not dry_run:
            for cmd in commands:
                try:
                    self.runner.run(*cmd)
                    applied += 1
                except YabaiError as exc:
                    errors.append(str(exc))

        return {
            "name": name,
            "dry_run": dry_run,
            "planned_commands": len(commands),
            "applied": applied,
            "commands": commands,
            "skipped": skipped,
            "errors": errors,
        }

    # ---- Scoped Rules Management ----

    def list_rules(self, agent_only: bool = False) -> list[dict[str, Any]]:
        rules = self.runner.query("rule", "--list") or []
        if agent_only:
            return [r for r in rules if str(r.get("label", "")).startswith(AGENT_RULE_PREFIX)]
        return rules

    def add_agent_rule(
        self,
        label: str,
        app_regex: str,
        title_regex: str | None = None,
        space: int | None = None,
        manage: str | None = None,
        sub_layer: str | None = None,
        grid: str | None = None,
    ) -> dict[str, Any]:
        full_label = label if label.startswith(AGENT_RULE_PREFIX) else f"{AGENT_RULE_PREFIX}{_slugify(label)}"
        self._remove_rule_if_exists(full_label)
        args = ["rule", "--add", f"label={full_label}", f"app={app_regex}"]
        if title_regex:
            args.append(f"title={title_regex}")
        if space is not None:
            args.append(f"space={space}")
        if manage in ("on", "off"):
            args.append(f"manage={manage}")
        if sub_layer in ("below", "normal", "above"):
            args.append(f"sub-layer={sub_layer}")
        if grid:
            args.append(f"grid={grid}")
        self.runner.run(*args)
        return {"label": full_label, "command": args}

    def remove_rule(self, label: str, force: bool = False) -> dict[str, Any]:
        if not label.startswith(AGENT_RULE_PREFIX) and not force:
            raise YabaiError(
                f"refusing to remove non-agent rule '{label}' without --force "
                f"(agent rules use prefix '{AGENT_RULE_PREFIX}')"
            )
        removed = self._remove_rule_if_exists(label)
        return {"label": label, "removed": removed}

    def prune_agent_rules(self, dry_run: bool = False) -> dict[str, Any]:
        leases = self.store.read_leases()
        active_labels = {
            lbl
            for rec in leases.values()
            for lbl in rec.get("rules", [])
        }
        agent_rules = self.list_rules(agent_only=True)
        orphans = [r["label"] for r in agent_rules if r.get("label") not in active_labels]
        if not dry_run:
            for lbl in orphans:
                self._remove_rule_if_exists(lbl)
        return {"dry_run": dry_run, "removed": orphans}

    def _remove_rule_if_exists(self, label: str) -> bool:
        rules = self.runner.query("rule", "--list") or []
        if any(r.get("label") == label for r in rules):
            self.runner.run("rule", "--remove", label)
            return True
        return False

    # ---- Doctor / Preflight ----

    def doctor(self) -> dict[str, Any]:
        checks: dict[str, Any] = {
            "binary": self.runner.binary,
            "version": self.runner.version(),
            "ax_helper": self.ax_bin,
            "daemon_responsive": False,
        }
        try:
            scene = self.build_scene()
            checks["daemon_responsive"] = True
            checks["metrics"] = scene["metrics"]
            checks["summary"] = scene["summary"]
        except YabaiError as exc:
            checks["error"] = str(exc)
            return checks

        agent_rules = self.list_rules(agent_only=True)
        leaked_signals = self.prune_agent_signals(dry_run=True)["removed"]
        leases = self.sandbox_list()
        os_st = self.os_state()
        pol = self.get_policy()
        checks["os_state"] = os_st
        checks["permissions"] = {
            "accessibility": bool(os_st.get("ax_trusted", False)),
            "screen_capture": bool(os_st.get("screen_capture_trusted", False)),
            "post_event": bool(os_st.get("post_event_trusted", False)),
        }
        policy_path = resolve_policy_path(self.policy_path)
        checks["policy"] = {
            "path": str(policy_path),
            "exists": policy_path.exists(),
            "allow_space_create_destroy": pol["allow_space_create_destroy"],
            "allow_global_input": bool(pol.get("allow_global_input", False)),
            "allow_virtual_display": bool(pol.get("allow_virtual_display", False)),
        }
        checks["storage"] = self.store.storage_stats()
        checks["agent_rules_count"] = len(agent_rules)
        checks["leaked_signals_count"] = len(leaked_signals)
        checks["active_leases"] = len([l for l in leases if not l["stale"]])
        checks["stale_leases"] = len([l for l in leases if l["stale"]])
        checks["barista_locked_spaces"] = sorted(load_barista_locked_spaces(self.barista_state_path))
        checks["profiles_available"] = len(self.store.list_profiles())
        return checks


# ---- Compact Serializers (Low-Token Agent Output) ----


def compact_scene(scene: dict[str, Any]) -> dict[str, Any]:
    """Strip zero/default/redundant fields and pack coordinates for ~70% smaller LLM payloads."""
    displays = []
    for d in scene.get("displays", []):
        u = d["usable_frame"]
        displays.append({
            "i": d["index"],
            "usable": [int(round(u["x"])), int(round(u["y"])), int(round(u["w"])), int(round(u["h"]))],
        })

    spaces = []
    for s in scene.get("spaces", []):
        entry: dict[str, Any] = {
            "i": s["index"],
            "d": s["display"],
            "t": s["type"],
            "n": s["window_count"],
        }
        if s.get("label"):
            entry["label"] = s["label"]
        if s.get("has_focus"):
            entry["focus"] = True
        elif s.get("is_visible"):
            entry["visible"] = True
        if s.get("is_native_fullscreen"):
            entry["fs"] = True
        if s.get("barista_locked"):
            entry["locked"] = True
        if s.get("lease"):
            entry["lease"] = s["lease"]["lease_id"]
        if s.get("eligible_for_sandbox"):
            entry["sandbox_ok"] = True
        spaces.append(entry)

    windows = []
    for w in scene.get("windows", []):
        f = w["frame"]
        entry = {
            "id": w["id"],
            "pid": w["pid"],
            "sp": w["space"],
            "app": w["app"],
            "f": [int(round(f["x"])), int(round(f["y"])), int(round(f["w"])), int(round(f["h"]))],
        }
        if w.get("title"):
            t = w["title"]
            entry["title"] = (t[:60] + "…") if len(t) > 61 else t
        if w.get("has_focus"):
            entry["focus"] = True
        if w.get("is_floating"):
            entry["float"] = True
        if w.get("sub_layer") and w["sub_layer"] != "below":
            entry["layer"] = w["sub_layer"]
        if w.get("computer_use_ready"):
            entry["cu"] = "ok"
        else:
            entry["cu"] = w.get("cu_block_reasons") or ["blocked"]
        windows.append(entry)

    return {
        "eligible_sandbox_spaces": scene.get("summary", {}).get("eligible_sandbox_spaces", []),
        "displays": displays,
        "spaces": spaces,
        "windows": windows,
    }


def compact_ax_tree(tree: dict[str, Any]) -> dict[str, Any]:
    """Strip noisy defaults from an AX tree dump so agents only pay tokens for actionable controls."""
    nodes = []
    for n in tree.get("nodes", []):
        item: dict[str, Any] = {"role": n.get("role", "")}
        for key in ("title", "description", "identifier", "value"):
            if n.get(key):
                item[key] = n[key]
        if n.get("enabled") is False:
            item["enabled"] = False
        if n.get("focused") is True:
            item["focused"] = True
        if n.get("actions"):
            item["actions"] = n["actions"]
        f = n.get("frame")
        if isinstance(f, dict):
            item["f"] = [int(f.get("x", 0)), int(f.get("y", 0)), int(f.get("w", 0)), int(f.get("h", 0))]
            item["rel"] = [int(f.get("rel_x", 0)), int(f.get("rel_y", 0))]
        nodes.append(item)

    out: dict[str, Any] = {
        "ax_trusted": tree.get("ax_trusted", False),
        "pid": tree.get("pid"),
        "window_id": tree.get("window_id"),
        "app": tree.get("app", ""),
        "count": len(nodes),
        "nodes": nodes,
    }
    return out


# ---- Formatting & CLI ----


def _print_scene_table(scene: dict[str, Any]) -> None:
    s = scene["summary"]
    print(
        f"Displays: {s['display_count']}  Spaces: {s['space_count']}  "
        f"Windows: {s['window_count']}  Eligible sandbox spaces: {s['eligible_sandbox_spaces']}"
    )
    print("\nSpaces:")
    for sp in scene["spaces"]:
        flags = []
        if sp["has_focus"]:
            flags.append("FOCUS")
        if sp["is_visible"]:
            flags.append("visible")
        if sp["is_native_fullscreen"]:
            flags.append("fullscreen")
        if sp["barista_locked"]:
            flags.append("locked")
        if sp["lease"]:
            flags.append(f"leased:{sp['lease']['lease_id']}")
        if sp["eligible_for_sandbox"]:
            flags.append("SANDBOX-ELIGIBLE")
        label = f" ({sp['label']})" if sp["label"] else ""
        print(
            f"  #{sp['index']}{label} [d{sp['display']} {sp['type']}] "
            f"wins={sp['window_count']} {' '.join(flags)}"
        )
    print("\nWindows:")
    for w in scene["windows"]:
        f = w["frame"]
        reasons = ",".join(w.get("cu_block_reasons", []))
        cu = "CU:ok" if w["computer_use_ready"] else f"CU:blocked({reasons})"
        fl = "float" if w["is_floating"] else "tile"
        foc = "*" if w["has_focus"] else " "
        title = (w["title"][:44] + "…") if len(w["title"]) > 45 else w["title"]
        print(
            f" {foc} id={w['id']} pid={w['pid']} sp={w['space']} [{fl}/{w['sub_layer']}] "
            f"{w['app']} — \"{title}\" ({int(f['x'])},{int(f['y'])} {int(f['w'])}x{int(f['h'])}) {cu}"
        )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="yaya",
        description="Yet Another Yabai — intelligent macOS window management and computer-use sandbox CLI for agents.",
    )
    p.add_argument("--json", action="store_true", help="output machine-readable JSON")
    p.add_argument("--compact", action="store_true", help="emit token-optimized compact JSON")
    sub = p.add_subparsers(dest="cmd", required=True)

    # doctor
    sub.add_parser("doctor", help="check yabai health, ax helper, OS shell state, insets, Barista locks, and stale state")

    # os-state & hud
    sub.add_parser("os-state", help="check Launchpad, Mission Control, Spotlight, screen lock, and human HID idle time")
    p_hud = sub.add_parser("hud", help="flash a click-through, non-activating visual indicator banner or window border")
    p_hud.add_argument("label", help="text shown on the indicator")
    p_hud.add_argument("--mode", default="banner", choices=["banner", "border"])
    p_hud.add_argument("--target", help="window ID or app/title regex (for --mode border)")
    p_hud.add_argument("--color", default="peach", choices=["peach", "green", "blue", "red"])
    p_hud.add_argument("--duration", type=float, default=1.4)

    # scene
    p_scene = sub.add_parser("scene", help="inspect displays, spaces, windows, and 2D occlusion")
    p_scene.add_argument("--space", type=int, help="filter to a single space index")

    # inspect-window
    p_insp = sub.add_parser("inspect-window", help="inspect a window by ID or app/title regex for computer use")
    p_insp.add_argument("target", help="window ID or app/title regex")

    # capture (#1)
    p_cap = sub.add_parser("capture", help="capture a specific window offscreen by CGWindowID (SCK or legacy)")
    p_cap.add_argument("target", help="window ID or app/title regex")
    p_cap.add_argument("--out", help="destination PNG path")
    p_cap.add_argument("--backend", default="auto", choices=["auto", "sck", "legacy"])
    p_cap.add_argument("--max-width", type=int, help="optional max dimension via sips -Z")
    p_cap.add_argument("--diff-against", help="previous PNG to compute pixel delta against")
    p_cap.add_argument("--roi", help="optional ROI for diffing (norm:x,y,w,h or px:x,y,w,h)")
    p_cap.add_argument("--min-delta-pct", type=float, default=0.5)

    # som (Track 1: Hybrid Grounding)
    p_som = sub.add_parser("som", help="capture window and render Vision OCR + AX Set-of-Mark grounding overlay")
    p_som.add_argument("target", help="window ID or app/title regex")
    p_som.add_argument("--out", help="annotated PNG output path")
    p_som.add_argument("--ocr", default="fast", choices=["fast", "accurate"])
    p_som.add_argument("--backend", default="auto", choices=["auto", "sck", "legacy"])
    p_som.add_argument("--prime-ax", action="store_true", help="scoped Electron/Chromium AX priming")
    p_som.add_argument("--no-ax", action="store_true", help="skip AX traversal and run pure Vision OCR")
    p_som.add_argument("--query", help="case-insensitive regex filter on element text/role/identifier")
    p_som.add_argument("--max-width", type=int)

    # toolkit (Track 2: Toolkit classification)
    p_tk = sub.add_parser("toolkit", help="classify target window UI toolkit and supported input delivery tiers")
    p_tk.add_argument("target", help="window ID or app/title regex")

    # input (Track 2: Tiered Background Input + Closed-Loop Verification)
    p_in = sub.add_parser("input", help="policy-gated 4-tier input delivery with optional closed-loop verification")
    p_in.add_argument("target", help="window ID or unambiguous app/title regex")
    p_in.add_argument(
        "--op",
        required=True,
        choices=["press", "showMenu", "setValue", "replaceSelection", "focus", "click", "doubleClick", "rightClick", "drag", "scroll", "key", "type"],
    )
    p_in.add_argument("--tier", default="auto", choices=["auto", "ax", "window", "focusAssisted", "global"])
    p_in.add_argument("--role")
    p_in.add_argument("--title")
    p_in.add_argument("--identifier")
    p_in.add_argument("--value", help="string value for setValue/replaceSelection or text for --op type")
    p_in.add_argument("--index", type=int, default=None, help="explicit match index for AX or --find disambiguation")
    p_in.add_argument("--snapshot", help="SoM snapshot ID for --mark")
    p_in.add_argument("--mark", type=int, help="SoM element ID from `yaya som`")
    p_in.add_argument("--find", help="one-shot regex to ground via SoM and target in a single call")
    p_in.add_argument("--x", type=float)
    p_in.add_argument("--y", type=float)
    p_in.add_argument("--to-x", type=float, help="drag destination X (window-relative logical pt)")
    p_in.add_argument("--to-y", type=float, help="drag destination Y (window-relative logical pt)")
    p_in.add_argument("--steps", type=int, help="interpolated drag steps (default 8)")
    p_in.add_argument("--dx", type=int, help="horizontal scroll wheel delta")
    p_in.add_argument("--dy", type=int, help="vertical scroll wheel delta")
    p_in.add_argument("--keycode", type=int)
    p_in.add_argument("--key", dest="key_name", help="human-readable key name (return, tab, escape, space, up, a..z, f1..f12)")
    p_in.add_argument("--flags", help="comma-separated modifiers: cmd,shift,option,ctrl")
    p_in.add_argument("--prime-ax", action="store_true")
    p_in.add_argument("--foreground", action="store_true", help="required for --tier global (must also be enabled in policy.json)")
    p_in.add_argument("--confirm-destructive", action="store_true")
    p_in.add_argument("--verify", action="store_true", help="closed-loop tri-signal verification around target ROI")
    p_in.add_argument("--wait-ms", type=int, default=250, help="post-action settle time for --verify")
    p_in.add_argument("--expect", choices=["dialog", "roi", "ax"], help="postcondition for --verify")

    # audit (Track 5: Audit journal inspection)
    p_aud = sub.add_parser("audit", help="inspect append-only yaya audit journal")
    aud_sub = p_aud.add_subparsers(dest="audit_cmd", required=True)
    p_aud_tail = aud_sub.add_parser("tail", help="print last N audit records")
    p_aud_tail.add_argument("--n", type=int, default=20)

    # assert-changed (#6 + Track 4 Tri-Signal Verification)
    p_ac = sub.add_parser("assert-changed", help="verify ROI/full pixel delta, semantic AX diff, or new modal dialog")
    p_ac.add_argument("target", help="window ID or app/title regex")
    p_ac.add_argument("--before", required=True, help="PNG captured before the action")
    p_ac.add_argument("--wait-ms", type=int, default=300, help="delay before capturing after-frame")
    p_ac.add_argument("--min-delta-pct", type=float, default=0.5)
    p_ac.add_argument("--roi", help="target region of interest (norm:x,y,w,h or px:x,y,w,h)")
    p_ac.add_argument("--expect", choices=["dialog", "roi", "ax"], help="specific postcondition required for verified=true")
    p_ac.add_argument("--out", help="optional destination path for after-frame")

    # wait-for (#2)
    p_wf = sub.add_parser("wait-for", help="event-driven wait using scoped yabai signals (auto-cleaned)")
    p_wf.add_argument("event", choices=["window-created", "title-change", "dialog", "window-destroyed"])
    p_wf.add_argument("--app", help="app regex filter")
    p_wf.add_argument("--title", help="title regex filter")
    p_wf.add_argument("--window", type=int, help="specific window ID")
    p_wf.add_argument("--timeout-sec", type=float, default=15.0)

    # ax-tree & ax-action (#3 + Track 1 priming)
    p_axt = sub.add_parser("ax-tree", help="dump semantic Accessibility tree for a window via yaya-ax")
    p_axt.add_argument("target", help="window ID or app/title regex")
    p_axt.add_argument("--interactive-only", action="store_true")
    p_axt.add_argument("--prime-ax", action="store_true", help="scoped Electron/Chromium AX priming")
    p_axt.add_argument("--strict", action="store_true")
    p_axt.add_argument("--max-depth", type=int, default=6)
    p_axt.add_argument("--max-nodes", type=int, default=120)
    p_axt.add_argument("--query", help="case-insensitive regex to filter returned AX nodes")

    p_axa = sub.add_parser("ax-action", help="perform policy-gated semantic Accessibility action")
    p_axa.add_argument("target", help="window ID or app/title regex")
    p_axa.add_argument("--role", help="AX role (e.g. AXButton, AXTextField)")
    p_axa.add_argument("--title", help="case-insensitive regex matching title/description/value")
    p_axa.add_argument("--identifier", help="exact AXIdentifier")
    p_axa.add_argument("--action", default="AXPress", help="AXPress, AXConfirm, focus, or set-value")
    p_axa.add_argument("--value", help="string value for set-value")
    p_axa.add_argument("--index", type=int, default=0, help="which match to act on")
    p_axa.add_argument("--prime-ax", action="store_true")
    p_axa.add_argument("--confirm-destructive", action="store_true")

    # macro (Track 5: Deterministic UI Macros)
    p_mac = sub.add_parser("macro", help="record, list, and replay SHA-256 verified deterministic UI macros")
    mac_sub = p_mac.add_subparsers(dest="mac_cmd", required=True)
    p_mrec = mac_sub.add_parser("record", help="start or stop recording verified yaya actions on a target window")
    p_mrec.add_argument("name")
    p_mrec.add_argument("--target", help="window ID or regex (required to start)")
    p_mrec.add_argument("--stop", action="store_true", help="finalize and save macro with SHA-256")
    mac_sub.add_parser("list", help="list saved macros and their SHA-256 digests")
    p_mrep = mac_sub.add_parser("replay", help="deterministically replay a reviewed macro (zero VLM tokens)")
    p_mrep.add_argument("name")
    p_mrep.add_argument("--target", required=True)
    p_mrep.add_argument("--review-sha256", help="SHA-256 of the reviewed macro JSON")
    p_mrep.add_argument("--dry-run", action="store_true")

    # sandbox
    p_sb = sub.add_parser("sandbox", help="manage isolated agent Space leases")
    sb_sub = p_sb.add_subparsers(dest="sb_cmd", required=True)

    p_acq = sb_sub.add_parser("acquire", help="lease an empty non-visible space (or create one with UUID verification)")
    p_acq.add_argument("--owner", required=True, help="agent or workflow owner name")
    p_acq.add_argument("--display", type=int, help="target display index")
    p_acq.add_argument("--layout", default="float", choices=["float", "bsp", "stack"])
    p_acq.add_argument("--label", help="optional yabai space label")
    p_acq.add_argument("--pid", type=int, help="owning process PID for GC tracking")
    p_acq.add_argument("--ttl-sec", type=int, default=3600, help="lease TTL in seconds")
    p_acq.add_argument("--no-create", action="store_true", help="fail instead of creating a new space")

    p_lch = sb_sub.add_parser("launch", help="install pre-launch exact-app rule and launch app onto leased space")
    p_lch.add_argument("--lease", required=True, help="lease ID from `sandbox acquire`")
    p_lch.add_argument("--app", required=True, help="exact macOS app name as reported by yabai")
    p_lch.add_argument("--title", help="optional title regex")
    p_lch.add_argument("--manage", default="off", choices=["on", "off"])
    p_lch.add_argument("--sub-layer", default="below", choices=["below", "normal", "above"])
    p_lch.add_argument("--grid", help="optional yabai grid (e.g. 10:10:1:1:8:8)")
    p_lch.add_argument("--wait-sec", type=float, default=10.0)
    p_lch.add_argument("--one-shot", action="store_true", help="remove the rule once the window is placed")
    p_lch.add_argument("command", nargs="*", help="optional command after -- instead of `open -g -a`")

    p_rel = sb_sub.add_parser("release", help="release a lease and clean up its rules/space")
    p_rel.add_argument("lease_id", help="lease ID to release")
    p_rel.add_argument("--destroy-space", action="store_true", help="destroy space if created by this lease and empty")
    p_rel.add_argument("--close-windows", action="store_true", help="close windows on the leased space")
    p_rel.add_argument("--dry-run", action="store_true")

    sb_sub.add_parser("list", help="list active and stale leases")

    p_gc = sb_sub.add_parser("gc", help="garbage-collect expired/dead leases and orphan agent rules")
    p_gc.add_argument("--dry-run", action="store_true")

    p_reap = sb_sub.add_parser("reap-all", help="release all active leases, close their windows, and destroy created spaces")
    p_reap.add_argument("--dry-run", action="store_true")

    p_vds = sb_sub.add_parser("vdisplay-start", help="(experimental) start a private CGVirtualDisplay holder for a lease")
    p_vds.add_argument("--lease", required=True)
    p_vds.add_argument("--width", type=int, default=1280)
    p_vds.add_argument("--height", type=int, default=720)
    p_vdst = sb_sub.add_parser("vdisplay-status", help="check virtual display ABI probe and active holders")
    p_vdst.add_argument("--lease")
    p_vdsp = sb_sub.add_parser("vdisplay-stop", help="stop a lease's virtual display holder")
    p_vdsp.add_argument("--lease", required=True)

    # arrange
    p_arr = sub.add_parser("arrange", help="apply a declarative multi-window layout preset")
    p_arr.add_argument(
        "preset",
        choices=["side-by-side", "focus-and-stack", "tri-pane", "grid", "center", "pip", "tile-bsp"],
    )
    p_arr.add_argument("--space", type=int, help="target space index")
    p_arr.add_argument("--lease", help="target leased space ID")
    p_arr.add_argument("--windows", help="comma-separated window IDs in slot order")
    p_arr.add_argument("--apps", help="comma-separated app names in slot order")
    p_arr.add_argument("--ratio", type=float, default=0.5, help="primary pane split ratio (0.2-0.8)")
    p_arr.add_argument("--width-frac", type=float, default=0.75)
    p_arr.add_argument("--height-frac", type=float, default=0.80)
    p_arr.add_argument("--corner", default="bottom-right", choices=["top-left", "top-right", "bottom-left", "bottom-right"])
    p_arr.add_argument("--allow-occupied", action="store_true", help="allow rearranging a non-leased occupied user space")
    p_arr.add_argument("--dry-run", action="store_true")
    p_arr.add_argument("--no-verify", action="store_true")

    # profile (#4)
    p_pr = sub.add_parser("profile", help="manage named workflow workspace profiles")
    pr_sub = p_pr.add_subparsers(dest="pr_cmd", required=True)
    pr_sub.add_parser("list", help="list available user and built-in profiles")
    p_prs = pr_sub.add_parser("save", help="save current space's apps as a reusable profile")
    p_prs.add_argument("name")
    p_prs.add_argument("--space", type=int)
    p_prs.add_argument("--preset", default="side-by-side")
    p_prs.add_argument("--ratio", type=float, default=0.55)
    p_prs.add_argument("--description", default="")
    p_pra = pr_sub.add_parser("apply", help="apply a named profile (with automatic pre-apply undo snapshot)")
    p_pra.add_argument("name")
    p_pra.add_argument("--space", type=int)
    p_pra.add_argument("--dry-run", action="store_true")
    p_pra.add_argument("--no-undo-snapshot", action="store_true")
    p_pru = pr_sub.add_parser("undo", help="restore the pre-apply snapshot for a profile")
    p_pru.add_argument("name")
    p_pru.add_argument("--dry-run", action="store_true")

    # snapshot
    p_sn = sub.add_parser("snapshot", help="save, diff, and restore workspace snapshots")
    sn_sub = p_sn.add_subparsers(dest="sn_cmd", required=True)
    p_sns = sn_sub.add_parser("save", help="save current topology")
    p_sns.add_argument("name")
    p_sns.add_argument("--space", type=int)
    sn_sub.add_parser("list", help="list saved snapshots")
    p_snd = sn_sub.add_parser("diff", help="diff live topology against snapshot")
    p_snd.add_argument("name")
    p_snr = sn_sub.add_parser("restore", help="restore windows/spaces from snapshot")
    p_snr.add_argument("name")
    p_snr.add_argument("--dry-run", action="store_true")

    # init-config & init-policy
    p_ic = sub.add_parser("init-config", help="create default ~/.config/yaya/config.json")
    p_ic.add_argument("--force", action="store_true", help="overwrite existing config file")
    p_ip = sub.add_parser("init-policy", help="create default ~/.config/yaya/policy.json safety guard")
    p_ip.add_argument("--force", action="store_true", help="overwrite existing policy file")

    # config (yabai config get/set/tune/export)
    p_cfg = sub.add_parser("config", help="inspect, mutate, tune, or export live yabai configuration")
    cfg_sub = p_cfg.add_subparsers(dest="cfg_cmd", required=True)
    p_cfgg = cfg_sub.add_parser("get", help="get live yabai config value(s)")
    p_cfgg.add_argument("key", nargs="?", help="specific yabai config key (omit for curated summary)")
    p_cfgs = cfg_sub.add_parser("set", help="set a yabai config key globally or on a specific space")
    p_cfgs.add_argument("key")
    p_cfgs.add_argument("value")
    p_cfgs.add_argument("--space", type=int, help="optional space index for per-space config")
    p_cfgt = cfg_sub.add_parser("tune", help="apply an ergonomic padding/gap/opacity preset")
    p_cfgt.add_argument("preset", choices=sorted(YABAI_TUNE_PRESETS.keys()))
    p_cfgt.add_argument("--dry-run", action="store_true")
    cfg_sub.add_parser("export", help="export live yabai config, rules, signals, and yaya user config as JSON")

    # win (smart window operations)
    p_win = sub.add_parser("win", help="smart window operations (focus, summon, scratchpad, swap, nudge)")
    win_sub = p_win.add_subparsers(dest="win_cmd", required=True)
    p_wfoc = win_sub.add_parser("focus", help="unminimize and focus window by ID or app/title regex")
    p_wfoc.add_argument("target")
    p_wsum = win_sub.add_parser("summon", help="pull window onto active space and focus it")
    p_wsum.add_argument("target")
    p_wsum.add_argument("--layout", choices=["center", "side-by-side"], help="optional post-summon placement")
    p_wscr = win_sub.add_parser("scratchpad", help="toggle any app as a centered floating scratchpad")
    p_wscr.add_argument("app_regex", help="app or title regex")
    p_wscr.add_argument("--width-frac", type=float)
    p_wscr.add_argument("--height-frac", type=float)
    p_wswp = win_sub.add_parser("swap", help="swap focused window in a direction")
    p_wswp.add_argument("direction", choices=["west", "east", "north", "south", "recent"])
    p_wnud = win_sub.add_parser("nudge", help="move floating window by relative pixel delta")
    p_wnud.add_argument("direction", choices=["left", "right", "up", "down"])
    p_wnud.add_argument("--step", type=int, default=60)
    p_wnud.add_argument("--target", help="optional window ID or regex (default: focused)")

    # space (smart space operations)
    p_sp = sub.add_parser("space", help="smart space operations (switch by index/label, clean empty spaces)")
    sp_sub = p_sp.add_subparsers(dest="sp_cmd", required=True)
    p_spsw = sp_sub.add_parser("switch", help="switch space by index, label, or next|prev|recent|first|last")
    p_spsw.add_argument("target")
    p_spcl = sp_sub.add_parser("clean", help="safely destroy empty, non-visible, unlocked, unleased spaces")
    p_spcl.add_argument("--dry-run", action="store_true")

    # wire (multi-harness MCP wiring)
    p_wire = sub.add_parser("wire", help="idempotently wire yaya MCP across Cursor, Claude, and Codex (with backups)")
    p_wire.add_argument("--targets", default="cursor,claude,codex", help="comma-separated list: cursor,claude,codex")
    p_wire.add_argument("--dry-run", action="store_true")

    # rules
    p_ru = sub.add_parser("rules", help="manage scoped yaya-* yabai rules")
    ru_sub = p_ru.add_subparsers(dest="ru_cmd", required=True)
    p_rul = ru_sub.add_parser("list", help="list yabai rules")
    p_rul.add_argument("--agent-only", action="store_true")
    p_rua = ru_sub.add_parser("add", help="add an agent-wm-* rule")
    p_rua.add_argument("--label", required=True)
    p_rua.add_argument("--app", required=True)
    p_rua.add_argument("--title")
    p_rua.add_argument("--space", type=int)
    p_rua.add_argument("--manage", choices=["on", "off"])
    p_rua.add_argument("--sub-layer", choices=["below", "normal", "above"])
    p_rua.add_argument("--grid")
    p_rur = ru_sub.add_parser("remove", help="remove a rule by label")
    p_rur.add_argument("label")
    p_rur.add_argument("--force", action="store_true", help="allow removing non-agent rules")
    p_rup = ru_sub.add_parser("prune-agent", help="remove orphan agent-wm-* rules not owned by an active lease")
    p_rup.add_argument("--dry-run", action="store_true")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    wm = YabaiWM()

    try:
        if args.cmd == "doctor":
            res = wm.doctor()
            print(json.dumps(res, indent=2))
        elif args.cmd == "os-state":
            res = wm.os_state()
            print(json.dumps(res, indent=2))
        elif args.cmd == "hud":
            res = wm.flash_hud(
                label=args.label,
                mode=args.mode,
                target=args.target,
                color=args.color,
                duration=args.duration,
            )
            print(json.dumps(res, indent=2))
        elif args.cmd == "scene":
            res = wm.build_scene(space_filter=args.space)
            if args.compact:
                print(json.dumps(compact_scene(res), separators=(",", ":")))
            elif args.json:
                print(json.dumps(res, indent=2))
            else:
                _print_scene_table(res)
        elif args.cmd == "inspect-window":
            res = wm.inspect_window(args.target)
            print(json.dumps(res, indent=2))
        elif args.cmd == "capture":
            res = wm.capture_window(
                target=args.target,
                out_path=args.out,
                max_width=args.max_width,
                diff_against=args.diff_against,
                min_delta_pct=args.min_delta_pct,
                backend=args.backend,
                roi=args.roi,
            )
            print(json.dumps(res, indent=2))
        elif args.cmd == "som":
            res = wm.som(
                target=args.target,
                out_path=args.out,
                ocr=args.ocr,
                prime_ax=args.prime_ax,
                no_ax=args.no_ax,
                query=args.query,
                backend=args.backend,
                max_width=args.max_width,
            )
            print(json.dumps(res, indent=2))
        elif args.cmd == "toolkit":
            res = wm.toolkit_info(args.target)
            print(json.dumps(res, indent=2))
        elif args.cmd == "input":
            res = wm.input_action(
                target=args.target,
                op=args.op,
                tier=args.tier,
                role=args.role,
                title_regex=args.title,
                identifier=args.identifier,
                value=args.value,
                index=args.index,
                snapshot=args.snapshot,
                mark=args.mark,
                find=args.find,
                x=args.x,
                y=args.y,
                to_x=args.to_x,
                to_y=args.to_y,
                steps=args.steps,
                dx=args.dx,
                dy=args.dy,
                keycode=args.keycode,
                key_name=args.key_name,
                flags=args.flags,
                foreground=args.foreground,
                confirm_destructive=args.confirm_destructive,
                prime_ax=args.prime_ax,
                verify=args.verify,
                wait_ms=args.wait_ms,
                expect=args.expect,
            )
            print(json.dumps(res, indent=2))
        elif args.cmd == "audit":
            if args.audit_cmd == "tail":
                print(json.dumps(wm.audit_tail(n=args.n), indent=2))
        elif args.cmd == "assert-changed":
            res = wm.assert_changed(
                target=args.target,
                before_path=args.before,
                wait_ms=args.wait_ms,
                min_delta_pct=args.min_delta_pct,
                out_path=args.out,
                roi=args.roi,
                expect=args.expect,
            )
            print(json.dumps(res, indent=2))
        elif args.cmd == "wait-for":
            res = wm.wait_for(
                event=args.event,
                app_regex=args.app,
                title_regex=args.title,
                window_id=args.window,
                timeout_sec=args.timeout_sec,
            )
            print(json.dumps(res, indent=2))
        elif args.cmd == "ax-tree":
            res = wm.ax_tree(
                target=args.target,
                interactive_only=args.interactive_only,
                max_depth=args.max_depth,
                max_nodes=args.max_nodes,
                query=args.query,
                compact=args.compact,
                prime_ax=args.prime_ax,
                strict=args.strict,
            )
            if args.compact:
                print(json.dumps(res, separators=(",", ":")))
            else:
                print(json.dumps(res, indent=2))
        elif args.cmd == "ax-action":
            res = wm.ax_action(
                target=args.target,
                role=args.role,
                title_regex=args.title,
                identifier=args.identifier,
                action=args.action,
                value=args.value,
                index=args.index,
                prime_ax=args.prime_ax,
                confirm_destructive=args.confirm_destructive,
            )
            print(json.dumps(res, indent=2))
        elif args.cmd == "macro":
            if args.mac_cmd == "record":
                res = wm.macro_record(args.name, target=args.target, stop=args.stop)
            elif args.mac_cmd == "list":
                res = wm.macro_list()
            elif args.mac_cmd == "replay":
                res = wm.macro_replay(
                    args.name,
                    target=args.target,
                    review_sha256=args.review_sha256,
                    dry_run=args.dry_run,
                )
            print(json.dumps(res, indent=2))
        elif args.cmd == "sandbox":
            if args.sb_cmd == "acquire":
                res = wm.sandbox_acquire(
                    owner=args.owner,
                    display=args.display,
                    layout=args.layout,
                    label=args.label,
                    pid=args.pid,
                    ttl_sec=args.ttl_sec,
                    create_if_needed=not args.no_create,
                )
            elif args.sb_cmd == "launch":
                cmd = args.command
                if cmd and cmd[0] == "--":
                    cmd = cmd[1:]
                res = wm.sandbox_launch(
                    lease_id=args.lease,
                    app=args.app,
                    title_regex=args.title,
                    manage=args.manage,
                    sub_layer=args.sub_layer,
                    grid=args.grid,
                    wait_sec=args.wait_sec,
                    one_shot=args.one_shot,
                    command=cmd or None,
                )
            elif args.sb_cmd == "release":
                res = wm.sandbox_release(
                    lease_id=args.lease_id,
                    destroy_space=args.destroy_space,
                    close_windows=args.close_windows,
                    dry_run=args.dry_run,
                )
            elif args.sb_cmd == "list":
                res = wm.sandbox_list()
            elif args.sb_cmd == "gc":
                res = wm.sandbox_gc(dry_run=args.dry_run)
            elif args.sb_cmd == "reap-all":
                res = wm.sandbox_reap_all(dry_run=args.dry_run)
            elif args.sb_cmd == "vdisplay-start":
                res = wm.vdisplay_start(args.lease, width=args.width, height=args.height)
            elif args.sb_cmd == "vdisplay-status":
                res = wm.vdisplay_status(lease_id=args.lease)
            elif args.sb_cmd == "vdisplay-stop":
                res = wm.vdisplay_stop(args.lease)
            print(json.dumps(res, indent=2))
        elif args.cmd == "arrange":
            wids = [int(x.strip()) for x in args.windows.split(",") if x.strip()] if args.windows else None
            apps = [x.strip() for x in args.apps.split(",") if x.strip()] if args.apps else None
            res = wm.arrange(
                preset=args.preset,
                space=args.space,
                lease_id=args.lease,
                window_ids=wids,
                apps=apps,
                ratio=args.ratio,
                width_frac=args.width_frac,
                height_frac=args.height_frac,
                corner=args.corner,
                allow_occupied=args.allow_occupied,
                dry_run=args.dry_run,
                verify=not args.no_verify,
            )
            print(json.dumps(res, indent=2))
        elif args.cmd == "profile":
            if args.pr_cmd == "list":
                res = wm.store.list_profiles()
            elif args.pr_cmd == "save":
                res = wm.profile_save(
                    args.name,
                    space=args.space,
                    preset=args.preset,
                    ratio=args.ratio,
                    description=args.description,
                )
            elif args.pr_cmd == "apply":
                res = wm.profile_apply(
                    args.name,
                    space=args.space,
                    dry_run=args.dry_run,
                    save_undo_snapshot=not args.no_undo_snapshot,
                )
            elif args.pr_cmd == "undo":
                res = wm.profile_undo(args.name, dry_run=args.dry_run)
            print(json.dumps(res, indent=2))
        elif args.cmd == "snapshot":
            if args.sn_cmd == "save":
                res = wm.snapshot_save(args.name, space_filter=args.space)
            elif args.sn_cmd == "list":
                res = wm.store.list_snapshots()
            elif args.sn_cmd == "diff":
                res = wm.snapshot_diff(args.name)
            elif args.sn_cmd == "restore":
                res = wm.snapshot_restore(args.name, dry_run=args.dry_run)
            print(json.dumps(res, indent=2))
        elif args.cmd == "init-config":
            res = wm.init_user_config(force=args.force)
            print(json.dumps(res, indent=2))
        elif args.cmd == "init-policy":
            res = wm.init_policy(force=args.force)
            print(json.dumps(res, indent=2))
        elif args.cmd == "config":
            if args.cfg_cmd == "get":
                res = wm.config_get_all(key=args.key)
            elif args.cfg_cmd == "set":
                res = wm.config_set(args.key, args.value, space=args.space)
            elif args.cfg_cmd == "tune":
                res = wm.config_tune(args.preset, dry_run=args.dry_run)
            elif args.cfg_cmd == "export":
                res = wm.config_export()
            print(json.dumps(res, indent=2))
        elif args.cmd == "win":
            if args.win_cmd == "focus":
                res = wm.win_focus(args.target)
            elif args.win_cmd == "summon":
                res = wm.win_summon(args.target, layout=args.layout)
            elif args.win_cmd == "scratchpad":
                res = wm.win_scratchpad(
                    args.app_regex,
                    width_frac=args.width_frac,
                    height_frac=args.height_frac,
                )
            elif args.win_cmd == "swap":
                res = wm.win_swap(args.direction)
            elif args.win_cmd == "nudge":
                res = wm.win_nudge(args.direction, step=args.step, target=args.target)
            print(json.dumps(res, indent=2))
        elif args.cmd == "space":
            if args.sp_cmd == "switch":
                res = wm.space_switch(args.target)
            elif args.sp_cmd == "clean":
                res = wm.space_clean(dry_run=args.dry_run)
            print(json.dumps(res, indent=2))
        elif args.cmd == "wire":
            targets = [t.strip() for t in args.targets.split(",") if t.strip()]
            res = wm.wire_harnesses(targets=targets, dry_run=args.dry_run)
            print(json.dumps(res, indent=2))
        elif args.cmd == "rules":
            if args.ru_cmd == "list":
                res = wm.list_rules(agent_only=args.agent_only)
            elif args.ru_cmd == "add":
                res = wm.add_agent_rule(
                    label=args.label,
                    app_regex=args.app,
                    title_regex=args.title,
                    space=args.space,
                    manage=args.manage,
                    sub_layer=args.sub_layer,
                    grid=args.grid,
                )
            elif args.ru_cmd == "remove":
                res = wm.remove_rule(args.label, force=args.force)
            elif args.ru_cmd == "prune-agent":
                res = wm.prune_agent_rules(dry_run=args.dry_run)
            print(json.dumps(res, indent=2))
        return 0
    except YabaiError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
