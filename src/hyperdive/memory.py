"""Procedural Skill & App-Landmark Memory for sub-second zero-LLM replay.

Stores verified UI workflows and window-relative element landmarks in a local
SQLite database (`.hyperdive/memory.db`, git-ignored). On repeat tasks:

1. Matches the goal + active window in <1 ms using token/bigram scoring.
2. Re-binds semantic targets (UIA stable_key / role+name) or window-relative
   visual coordinates to the live ScreenDelta.
3. Builds a normal `ActionBatch` with live preconditions + hashes and executes
   it through `SpeculativeExecutor` — so `EpochClock`, Tutor/Control posture,
   `SafetyPolicy`, native `ConfirmGate`, and the hardware kill-switch remain
   100% enforced and unbypassable.
4. Automatically refuses to persist secrets, passwords, or sensitive windows,
   and decays recipes that fail or drift so stale macros self-heal via LLM.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from hyperdive.capture import (
    DEFAULT_SENSITIVE_PROCESSES,
    DEFAULT_SENSITIVE_TITLE_KEYWORDS,
    PrivacyMask,
)
from hyperdive.protocol import (
    ActionBatch,
    ActionOp,
    ActionStep,
    ActiveWindow,
    BatchPreconditions,
    Rect,
    UiNode,
)

_STOP_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "the",
        "to",
        "in",
        "on",
        "at",
        "of",
        "for",
        "with",
        "my",
        "please",
        "just",
        "now",
        "can",
        "you",
        "me",
        "it",
        "this",
        "that",
    }
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{12,}\b", re.IGNORECASE),
    re.compile(r"(?:password|passwd|secret|api[_-]?key|token)\s*[:=]\s*\S+", re.IGNORECASE),
    re.compile(r"\b(?:\d[ -]*?){13,19}\b"),  # payment card digits
)


def default_memory_db_path(base_dir: Path | None = None) -> Path:
    """Return default git-ignored SQLite path `<repo>/.hyperdive/memory.db`."""
    root = (base_dir or Path.cwd()).resolve()
    return root / ".hyperdive" / "memory.db"


def contains_secret_pattern(text: str) -> bool:
    """Return True if text resembles an API key, token, password assignment, or card number."""
    if not text:
        return False
    return any(pat.search(text) is not None for pat in _SECRET_PATTERNS)


_PRIVACY_MASK = PrivacyMask()


def is_sensitive_window(win: ActiveWindow | None) -> bool:
    """Return True if the active window is a password manager, banking page, or credential dialog."""
    if win is None:
        return False
    return _PRIVACY_MASK.is_sensitive(win)


def _stem_token(tok: str) -> str:
    if len(tok) > 5 and tok.endswith("ing"):
        return tok[:-3]
    if len(tok) > 4 and tok.endswith("ed"):
        return tok[:-2]
    if len(tok) > 4 and tok.endswith("es"):
        return tok[:-2]
    if len(tok) > 3 and tok.endswith("s"):
        return tok[:-1]
    return tok


def normalize_tokens(text: str) -> tuple[str, ...]:
    """Extract normalized, lightly stemmed content tokens for fast <1ms similarity scoring."""
    raw = re.findall(r"[a-z0-9]+", text.lower())
    out = [_stem_token(t) for t in raw if t and t not in _STOP_WORDS]
    if not out:
        out = [t for t in raw if t]
    return tuple(out)


def _token_similarity(a: Sequence[str], b: Sequence[str]) -> float:
    if not a or not b:
        return 0.0
    set_a = set(a)
    set_b = set(b)
    inter = len(set_a & set_b)
    if inter == 0:
        return 0.0
    dice = (2.0 * inter) / (len(set_a) + len(set_b))
    if len(a) >= 2 and len(b) >= 2:
        bg_a = set(zip(a, a[1:]))
        bg_b = set(zip(b, b[1:]))
        bg_inter = len(bg_a & bg_b)
        bg_dice = (2.0 * bg_inter) / (len(bg_a) + len(bg_b)) if (bg_a and bg_b) else 0.0
        return 0.75 * dice + 0.25 * bg_dice
    return dice


@dataclass(frozen=True, slots=True)
class RecordedStep:
    """Portable, resolution-independent representation of a verified ActionStep."""

    op: str
    target_role: str = ""
    target_name: str = ""
    target_stable_key: str = ""
    target_src: str = ""  # "uia" | "ocr" | "visual" | ""
    rel_x: float | None = None
    rel_y: float | None = None
    button: str = "left"
    text: str = ""
    keys: tuple[str, ...] = ()
    delta: int = 0
    label: str = ""
    ms: int = 0
    timeout_ms: int = 400
    app: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"op": self.op}
        if self.target_role:
            d["target_role"] = self.target_role
        if self.target_name:
            d["target_name"] = self.target_name
        if self.target_stable_key:
            d["target_stable_key"] = self.target_stable_key
        if self.target_src:
            d["target_src"] = self.target_src
        if self.rel_x is not None and self.rel_y is not None:
            d["rel_x"] = round(self.rel_x, 5)
            d["rel_y"] = round(self.rel_y, 5)
        if self.button != "left":
            d["button"] = self.button
        if self.text:
            d["text"] = self.text
        if self.keys:
            d["keys"] = list(self.keys)
        if self.delta:
            d["delta"] = self.delta
        if self.label:
            d["label"] = self.label
        if self.ms:
            d["ms"] = self.ms
        if self.timeout_ms != 400:
            d["timeout_ms"] = self.timeout_ms
        if self.app:
            d["app"] = self.app
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RecordedStep:
        op = ActionOp(str(data.get("op", "")).strip().lower()).value
        keys = tuple(str(k).strip().lower() for k in (data.get("keys") or []) if str(k).strip())
        rel_x = float(data["rel_x"]) if data.get("rel_x") is not None else None
        rel_y = float(data["rel_y"]) if data.get("rel_y") is not None else None
        return cls(
            op=op,
            target_role=str(data.get("target_role", "")).strip(),
            target_name=str(data.get("target_name", "")).strip(),
            target_stable_key=str(data.get("target_stable_key", "")).strip(),
            target_src=str(data.get("target_src", "")).strip().lower(),
            rel_x=rel_x,
            rel_y=rel_y,
            button=str(data.get("button", "left")).strip().lower() or "left",
            text=str(data.get("text", "")),
            keys=keys,
            delta=int(data.get("delta", 0)),
            label=str(data.get("label", "")).strip(),
            ms=max(0, min(5000, int(data.get("ms", 0)))),
            timeout_ms=max(50, min(10_000, int(data.get("timeout_ms", 400)))),
            app=str(data.get("app", "")).strip(),
        )

    @classmethod
    def from_action_step(
        cls,
        step: ActionStep,
        *,
        node: UiNode | None,
        active_window: ActiveWindow | None,
    ) -> RecordedStep | None:
        """Convert an executed ActionStep into a portable RecordedStep (returns None if non-cacheable)."""
        if step.op in (ActionOp.DONE, ActionOp.ASK_USER):
            return None
        if node is not None and node.sensitive:
            return None
        if is_sensitive_window(active_window):
            return None
        if step.text and contains_secret_pattern(step.text):
            return None

        rel_x: float | None = None
        rel_y: float | None = None
        target_role = ""
        target_name = ""
        target_stable_key = ""
        target_src = ""

        win_rect = active_window.rect if active_window is not None else None
        if node is not None:
            target_role = node.role
            target_name = node.name
            target_stable_key = node.stable_key
            target_src = node.src
            cx = node.rect.x + node.rect.w / 2.0
            cy = node.rect.y + node.rect.h / 2.0
            if win_rect is not None and not win_rect.is_empty:
                rel_x = (cx - win_rect.x) / win_rect.w
                rel_y = (cy - win_rect.y) / win_rect.h
        elif step.x is not None and step.y is not None:
            target_src = "visual"
            if win_rect is not None and not win_rect.is_empty:
                rel_x = (step.x - win_rect.x) / win_rect.w
                rel_y = (step.y - win_rect.y) / win_rect.h
            else:
                return None  # Cannot store portable visual step without window frame.

        return cls(
            op=step.op.value,
            target_role=target_role,
            target_name=target_name,
            target_stable_key=target_stable_key,
            target_src=target_src,
            rel_x=rel_x,
            rel_y=rel_y,
            button=step.button,
            text=step.text,
            keys=step.keys,
            delta=step.delta,
            label=step.label,
            ms=step.ms,
            timeout_ms=step.timeout_ms,
            app=step.app,
        )

    def resolve_to_action_step(
        self,
        *,
        node_map: Mapping[int, UiNode],
        active_window: ActiveWindow,
    ) -> tuple[ActionStep, UiNode | None] | None:
        """Bind this RecordedStep to live screen state; returns None if target drifted away."""
        op = ActionOp(self.op)
        btn = self.button if self.button in ("left", "right", "middle") else "left"

        # Pure non-targeted ops resolve directly.
        if not self.target_src and not self.target_name and not self.target_stable_key and self.rel_x is None:
            return (
                ActionStep(
                    op=op,
                    button=btn,  # type: ignore[arg-type]
                    text=self.text,
                    keys=self.keys,
                    delta=self.delta,
                    label=self.label,
                    ms=self.ms,
                    timeout_ms=self.timeout_ms,
                    app=self.app,
                ),
                None,
            )

        # Semantic UIA / OCR element binding (never guesses blind coordinates if element is gone).
        if self.target_src in ("uia", "ocr") or self.target_stable_key or self.target_name:
            matched = _match_live_node(
                node_map=node_map,
                active_window=active_window,
                stable_key=self.target_stable_key,
                role=self.target_role,
                name=self.target_name,
                rel_x=self.rel_x,
                rel_y=self.rel_y,
            )
            if matched is None:
                return None
            return (
                ActionStep(
                    op=op,
                    id=matched.id,
                    button=btn,  # type: ignore[arg-type]
                    text=self.text,
                    keys=self.keys,
                    delta=self.delta,
                    label=self.label or matched.name[:28],
                    ms=self.ms,
                    timeout_ms=self.timeout_ms,
                    app=self.app,
                ),
                matched,
            )

        # Window-relative visual coordinate binding (for 2D games / Canvas apps).
        if self.target_src == "visual" and self.rel_x is not None and self.rel_y is not None:
            rect = active_window.rect
            if rect.is_empty:
                return None
            if not (0.0 <= self.rel_x <= 1.0 and 0.0 <= self.rel_y <= 1.0):
                return None
            px = int(round(rect.x + self.rel_x * rect.w))
            py = int(round(rect.y + self.rel_y * rect.h))
            return (
                ActionStep(
                    op=op,
                    x=px,
                    y=py,
                    button=btn,  # type: ignore[arg-type]
                    text=self.text,
                    keys=self.keys,
                    delta=self.delta,
                    label=self.label,
                    ms=self.ms,
                    timeout_ms=self.timeout_ms,
                    app=self.app,
                ),
                None,
            )

        return None


def _distance_to_rel(node: UiNode, win: ActiveWindow, rel_x: float | None, rel_y: float | None) -> float:
    if rel_x is None or rel_y is None or win.rect.is_empty:
        return 0.0
    nx = (node.rect.x + node.rect.w / 2.0 - win.rect.x) / win.rect.w
    ny = (node.rect.y + node.rect.h / 2.0 - win.rect.y) / win.rect.h
    return abs(nx - rel_x) + abs(ny - rel_y)


def _match_live_node(
    *,
    node_map: Mapping[int, UiNode],
    active_window: ActiveWindow,
    stable_key: str,
    role: str,
    name: str,
    rel_x: float | None,
    rel_y: float | None,
) -> UiNode | None:
    nodes = list(node_map.values())
    if not nodes:
        return None

    # 1. Exact stable_key match (highest precision).
    if stable_key:
        exact_key = [n for n in nodes if n.stable_key and n.stable_key == stable_key]
        if exact_key:
            exact_key.sort(key=lambda n: _distance_to_rel(n, active_window, rel_x, rel_y))
            return exact_key[0]

    role_l = role.lower()
    name_l = name.lower()

    # 2. Exact (role, name) match.
    if name_l:
        exact_rn = [
            n for n in nodes if n.name.lower() == name_l and (not role_l or n.role.lower() == role_l)
        ]
        if exact_rn:
            exact_rn.sort(key=lambda n: _distance_to_rel(n, active_window, rel_x, rel_y))
            return exact_rn[0]

        # 3. Exact name match regardless of role.
        exact_n = [n for n in nodes if n.name.lower() == name_l]
        if exact_n:
            exact_n.sort(key=lambda n: _distance_to_rel(n, active_window, rel_x, rel_y))
            return exact_n[0]

        # 4. High token overlap on same role (>= 0.8 similarity).
        q_toks = normalize_tokens(name_l)
        best_node: UiNode | None = None
        best_score = 0.0
        for n in nodes:
            if role_l and n.role.lower() != role_l:
                continue
            sim = _token_similarity(q_toks, normalize_tokens(n.name))
            if sim > best_score:
                best_score = sim
                best_node = n
        if best_node is not None and best_score >= 0.8:
            return best_node

    return None


@dataclass(frozen=True, slots=True)
class LearnedSkill:
    """Cached multi-step UI procedure that can replay locally in milliseconds."""

    skill_id: str
    goal: str
    exe: str
    title_hint: str
    steps: tuple[RecordedStep, ...]
    success_count: int
    fail_count: int
    avg_ms: float
    last_used_ts: int
    created_ts: int
    score: float = 0.0

    @property
    def success_rate(self) -> float:
        total = self.success_count + self.fail_count
        return (self.success_count / total) if total > 0 else 0.0

    @property
    def starts_with_open_app(self) -> bool:
        return bool(self.steps) and self.steps[0].op == ActionOp.OPEN_APP.value

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "goal": self.goal,
            "exe": self.exe,
            "title_hint": self.title_hint,
            "steps": [s.to_dict() for s in self.steps],
            "success_count": self.success_count,
            "fail_count": self.fail_count,
            "success_rate": round(self.success_rate, 3),
            "avg_ms": round(self.avg_ms, 2),
            "score": round(self.score, 3),
            "last_used_ts": self.last_used_ts,
        }


@dataclass(frozen=True, slots=True)
class AppAnchor:
    """Learned window-relative location of a button/region inside an app or 2D game."""

    anchor_id: str
    exe: str
    label: str
    role: str
    rel_x: float
    rel_y: float
    rel_w: float
    rel_h: float
    src: str
    hits: int
    last_seen_ts: int

    def resolve_point(self, active_window: ActiveWindow) -> tuple[int, int] | None:
        if active_window.rect.is_empty:
            return None
        return (
            int(round(active_window.rect.x + self.rel_x * active_window.rect.w)),
            int(round(active_window.rect.y + self.rel_y * active_window.rect.h)),
        )

    def to_dict(self, active_window: ActiveWindow | None = None) -> dict[str, Any]:
        d: dict[str, Any] = {
            "anchor_id": self.anchor_id,
            "exe": self.exe,
            "label": self.label,
            "role": self.role,
            "rel_xy": [round(self.rel_x, 4), round(self.rel_y, 4)],
            "rel_wh": [round(self.rel_w, 4), round(self.rel_h, 4)],
            "src": self.src,
            "hits": self.hits,
        }
        if active_window is not None and active_window.exe.lower() == self.exe.lower():
            pt = self.resolve_point(active_window)
            if pt is not None:
                d["live_xy"] = [pt[0], pt[1]]
        return d


class GorusBridge:
    """Optional semantic long-term memory bridge to `chadixearth/gorus` (pure Go CLI).

    - Never runs on the <1ms hot procedural replay path (SQLite handles exact UI replay).
    - Only used asynchronously when mirroring newly learned non-sensitive skill summaries
      and during LLM fallback (`format_hints`) to inject cross-project semantic / entity-graph notes.
    """

    def __init__(
        self,
        *,
        binary: str | None = None,
        namespace: str | None = None,
        enabled: bool = True,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.namespace = (namespace or os.environ.get("HYPERDIVE_GORUS_NS") or "hyperdive").strip() or "hyperdive"
        env_bin = os.environ.get("HYPERDIVE_GORUS_BIN", "").strip()
        self.binary: str | None = (
            (binary or env_bin or shutil.which("gorus")) if enabled else None
        )
        self._runner = runner or subprocess.run

    @property
    def available(self) -> bool:
        return bool(self.binary)

    def search(self, query: str, *, limit: int = 3, timeout_s: float = 0.35) -> list[dict[str, Any]]:
        if not self.binary or not query.strip():
            return []
        try:
            proc = self._runner(
                [
                    self.binary,
                    "search",
                    query.strip()[:160],
                    "-k",
                    str(max(1, min(10, limit))),
                    "-ns",
                    self.namespace,
                    "-json",
                ],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return []
            raw = json.loads(proc.stdout)
            if not isinstance(raw, list):
                return []
            notes: list[dict[str, Any]] = []
            for item in raw:
                if not isinstance(item, dict):
                    continue
                score = float(item.get("score", 0.0))
                if score < 0.25:
                    continue
                mem = item.get("memory") or {}
                text = str(mem.get("text", "")).strip()
                if not text or contains_secret_pattern(text):
                    continue
                note: dict[str, Any] = {
                    "text": text[:240],
                    "kind": str(mem.get("kind", "note")),
                    "score": round(score, 3),
                }
                if item.get("via"):
                    note["via"] = str(item["via"])
                notes.append(note)
            return notes[:limit]
        except Exception:
            return []

    def mirror_skill(self, skill: LearnedSkill, *, async_write: bool = True) -> bool:
        if not self.binary:
            return False
        step_ops = " -> ".join(
            f"{s.op}({s.target_name or s.app or '+'.join(s.keys) or 'pos'})" for s in skill.steps[:6]
        )
        summary = f"HyperDive skill [{skill.exe or 'any'}]: {skill.goal} | steps: {step_ops}"
        if contains_secret_pattern(summary):
            return False
        tags = f"hyperdive,{skill.exe}" if skill.exe else "hyperdive"
        cmd = [
            self.binary,
            "add",
            summary[:400],
            "-kind",
            "pattern",
            "-tags",
            tags,
            "-ns",
            self.namespace,
            "-imp",
            "3",
        ]

        def _write() -> bool:
            try:
                proc = self._runner(cmd, capture_output=True, text=True, timeout=1.5, check=False)
                return proc.returncode == 0
            except Exception:
                return False

        if async_write:
            threading.Thread(target=_write, name="hyperdive-gorus-sync", daemon=True).start()
            return True
        return _write()


class ProceduralMemory:
    """Thread-safe local SQLite store for learned workflows and app landmarks."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        gorus: GorusBridge | None = None,
        enable_gorus: bool | None = None,
    ) -> None:
        self._lock = threading.Lock()
        is_in_memory = str(db_path) == ":memory:"
        if db_path is None:
            resolved = default_memory_db_path()
            resolved.parent.mkdir(parents=True, exist_ok=True)
            self.db_path: Path | str = resolved
            conn_target = str(resolved)
        elif is_in_memory:
            self.db_path = ":memory:"
            conn_target = ":memory:"
        else:
            p = Path(db_path).resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            self.db_path = p
            conn_target = str(p)

        use_gorus = (not is_in_memory) if enable_gorus is None else enable_gorus
        self.gorus: GorusBridge | None = gorus if gorus is not None else (GorusBridge(enabled=use_gorus) if use_gorus else None)

        self._conn = sqlite3.connect(conn_target, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS skills (
                    skill_id TEXT PRIMARY KEY,
                    goal TEXT NOT NULL,
                    goal_tokens TEXT NOT NULL,
                    exe TEXT NOT NULL,
                    title_hint TEXT NOT NULL DEFAULT '',
                    steps_json TEXT NOT NULL,
                    success_count INTEGER NOT NULL DEFAULT 1,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    avg_ms REAL NOT NULL DEFAULT 0.0,
                    last_used_ts INTEGER NOT NULL,
                    created_ts INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_skills_exe ON skills(exe);

                CREATE TABLE IF NOT EXISTS app_anchors (
                    anchor_id TEXT PRIMARY KEY,
                    exe TEXT NOT NULL,
                    label TEXT NOT NULL,
                    label_tokens TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'Button',
                    rel_x REAL NOT NULL,
                    rel_y REAL NOT NULL,
                    rel_w REAL NOT NULL,
                    rel_h REAL NOT NULL,
                    src TEXT NOT NULL DEFAULT 'uia',
                    hits INTEGER NOT NULL DEFAULT 1,
                    last_seen_ts INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_anchors_exe ON app_anchors(exe);
                """
            )
            self._conn.commit()

    def remember_skill(
        self,
        *,
        goal: str,
        exe: str,
        steps: Sequence[RecordedStep],
        title_hint: str = "",
        elapsed_ms: float = 0.0,
    ) -> LearnedSkill | None:
        clean_goal = goal.strip()
        if not clean_goal or not steps:
            return None
        if contains_secret_pattern(clean_goal):
            return None
        for st in steps:
            if st.text and contains_secret_pattern(st.text):
                return None

        tokens = normalize_tokens(clean_goal)
        if not tokens:
            return None
        clean_exe = exe.strip().lower()
        if any(k in clean_exe for k in DEFAULT_SENSITIVE_PROCESSES):
            return None
        if title_hint and any(k in title_hint.lower() for k in DEFAULT_SENSITIVE_TITLE_KEYWORDS):
            return None

        key_raw = f"{clean_exe}|{' '.join(sorted(set(tokens)))}"
        skill_id = hashlib.blake2b(key_raw.encode("utf-8"), digest_size=8).hexdigest()
        now_ts = int(time.time())
        steps_json = json.dumps([s.to_dict() for s in steps], ensure_ascii=False, separators=(",", ":"))
        tok_str = " ".join(tokens)

        with self._lock:
            row = self._conn.execute(
                "SELECT success_count, fail_count, avg_ms, created_ts FROM skills WHERE skill_id = ?",
                (skill_id,),
            ).fetchone()
            if row is not None:
                prev_succ = int(row["success_count"])
                new_succ = prev_succ + 1
                prev_avg = float(row["avg_ms"])
                new_avg = ((prev_avg * prev_succ) + elapsed_ms) / new_succ if elapsed_ms > 0 else prev_avg
                self._conn.execute(
                    """
                    UPDATE skills
                    SET goal = ?, goal_tokens = ?, title_hint = ?, steps_json = ?,
                        success_count = ?, avg_ms = ?, last_used_ts = ?
                    WHERE skill_id = ?
                    """,
                    (clean_goal, tok_str, title_hint[:120], steps_json, new_succ, new_avg, now_ts, skill_id),
                )
                fail_cnt = int(row["fail_count"])
                created_ts = int(row["created_ts"])
            else:
                new_succ = 1
                fail_cnt = 0
                new_avg = float(elapsed_ms)
                created_ts = now_ts
                self._conn.execute(
                    """
                    INSERT INTO skills
                        (skill_id, goal, goal_tokens, exe, title_hint, steps_json,
                         success_count, fail_count, avg_ms, last_used_ts, created_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        skill_id,
                        clean_goal,
                        tok_str,
                        clean_exe,
                        title_hint[:120],
                        steps_json,
                        new_succ,
                        fail_cnt,
                        new_avg,
                        now_ts,
                        created_ts,
                    ),
                )
            self._conn.commit()

        skill = LearnedSkill(
            skill_id=skill_id,
            goal=clean_goal,
            exe=clean_exe,
            title_hint=title_hint[:120],
            steps=tuple(steps),
            success_count=new_succ,
            fail_count=fail_cnt,
            avg_ms=new_avg,
            last_used_ts=now_ts,
            created_ts=created_ts,
            score=1.0,
        )
        if self.gorus is not None and self.gorus.available and new_succ == 1:
            self.gorus.mirror_skill(skill, async_write=True)
        return skill

    def remember_anchor(
        self,
        *,
        exe: str,
        label: str,
        role: str = "Button",
        rect: Rect | None = None,
        active_window: ActiveWindow | None = None,
        rel_x: float | None = None,
        rel_y: float | None = None,
        rel_w: float = 0.04,
        rel_h: float = 0.04,
        src: str = "uia",
    ) -> AppAnchor | None:
        clean_exe = exe.strip().lower()
        clean_label = label.strip()
        if not clean_exe or not clean_label:
            return None
        if any(k in clean_exe for k in DEFAULT_SENSITIVE_PROCESSES) or is_sensitive_window(active_window):
            return None
        if contains_secret_pattern(clean_label):
            return None

        if rel_x is None or rel_y is None:
            if rect is None or active_window is None or active_window.rect.is_empty:
                return None
            wr = active_window.rect
            rel_x = (rect.x + rect.w / 2.0 - wr.x) / wr.w
            rel_y = (rect.y + rect.h / 2.0 - wr.y) / wr.h
            rel_w = rect.w / wr.w
            rel_h = rect.h / wr.h

        if not (0.0 <= rel_x <= 1.0 and 0.0 <= rel_y <= 1.0):
            return None

        toks = normalize_tokens(clean_label)
        anchor_id = hashlib.blake2b(
            f"{clean_exe}|{role.lower()}|{clean_label.lower()}".encode("utf-8"),
            digest_size=8,
        ).hexdigest()
        now_ts = int(time.time())

        with self._lock:
            row = self._conn.execute(
                "SELECT hits FROM app_anchors WHERE anchor_id = ?",
                (anchor_id,),
            ).fetchone()
            if row is not None:
                hits = int(row["hits"]) + 1
                self._conn.execute(
                    """
                    UPDATE app_anchors
                    SET rel_x = ?, rel_y = ?, rel_w = ?, rel_h = ?, src = ?, hits = ?, last_seen_ts = ?
                    WHERE anchor_id = ?
                    """,
                    (rel_x, rel_y, rel_w, rel_h, src, hits, now_ts, anchor_id),
                )
            else:
                hits = 1
                self._conn.execute(
                    """
                    INSERT INTO app_anchors
                        (anchor_id, exe, label, label_tokens, role, rel_x, rel_y, rel_w, rel_h, src, hits, last_seen_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        anchor_id,
                        clean_exe,
                        clean_label[:100],
                        " ".join(toks),
                        role[:40],
                        rel_x,
                        rel_y,
                        rel_w,
                        rel_h,
                        src,
                        hits,
                        now_ts,
                    ),
                )
            self._conn.commit()

        return AppAnchor(
            anchor_id=anchor_id,
            exe=clean_exe,
            label=clean_label[:100],
            role=role[:40],
            rel_x=rel_x,
            rel_y=rel_y,
            rel_w=rel_w,
            rel_h=rel_h,
            src=src,
            hits=hits,
            last_seen_ts=now_ts,
        )

    def _row_to_skill(self, row: sqlite3.Row, score: float = 0.0) -> LearnedSkill:
        raw_steps = json.loads(row["steps_json"])
        steps = tuple(RecordedStep.from_dict(item) for item in raw_steps)
        return LearnedSkill(
            skill_id=str(row["skill_id"]),
            goal=str(row["goal"]),
            exe=str(row["exe"]),
            title_hint=str(row["title_hint"]),
            steps=steps,
            success_count=int(row["success_count"]),
            fail_count=int(row["fail_count"]),
            avg_ms=float(row["avg_ms"]),
            last_used_ts=int(row["last_used_ts"]),
            created_ts=int(row["created_ts"]),
            score=score,
        )

    def get_skill(self, skill_id: str) -> LearnedSkill | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM skills WHERE skill_id = ?",
                (skill_id.strip(),),
            ).fetchone()
        return self._row_to_skill(row, score=1.0) if row is not None else None

    def search_skills(self, goal: str, *, exe: str = "", limit: int = 5) -> list[LearnedSkill]:
        q_tokens = normalize_tokens(goal)
        clean_exe = exe.strip().lower()
        with self._lock:
            rows = self._conn.execute("SELECT * FROM skills").fetchall()

        scored: list[LearnedSkill] = []
        for row in rows:
            skill = self._row_to_skill(row)
            cand_tokens = tuple(str(row["goal_tokens"]).split())
            sim = _token_similarity(q_tokens, cand_tokens) if q_tokens else 0.5
            if sim <= 0.0:
                continue

            # Boost same-app workflows; penalize mismatched non-launcher workflows.
            if clean_exe and skill.exe:
                if skill.exe == clean_exe:
                    sim = min(1.0, sim + 0.12)
                elif not skill.starts_with_open_app:
                    sim *= 0.55

            scored.append(
                LearnedSkill(
                    skill_id=skill.skill_id,
                    goal=skill.goal,
                    exe=skill.exe,
                    title_hint=skill.title_hint,
                    steps=skill.steps,
                    success_count=skill.success_count,
                    fail_count=skill.fail_count,
                    avg_ms=skill.avg_ms,
                    last_used_ts=skill.last_used_ts,
                    created_ts=skill.created_ts,
                    score=sim,
                )
            )

        scored.sort(key=lambda s: (s.score * (0.5 + 0.5 * s.success_rate), s.success_count, s.last_used_ts), reverse=True)
        return scored[: max(1, limit)]

    def match_for_replay(
        self,
        goal: str,
        *,
        active_window: ActiveWindow,
        min_score: float = 0.72,
    ) -> LearnedSkill | None:
        """Return the top high-confidence, reliable skill eligible for instant local replay."""
        candidates = self.search_skills(goal, exe=active_window.exe, limit=3)
        for cand in candidates:
            if cand.score < min_score:
                continue
            if cand.success_count < 1 or cand.success_rate < 0.6:
                continue
            if cand.exe and not cand.starts_with_open_app:
                if active_window.exe.lower() != cand.exe.lower():
                    continue
            return cand
        return None

    def build_replay_batch(
        self,
        skill: LearnedSkill,
        *,
        epoch: int,
        node_map: Mapping[int, UiNode],
        active_window: ActiveWindow,
    ) -> ActionBatch | None:
        """Re-bind a LearnedSkill to live UI elements and produce a verified ActionBatch."""
        if not skill.steps:
            return None
        resolved_steps: list[ActionStep] = []
        req_ids: list[int] = []
        req_hashes: dict[int, str] = {}

        for rec in skill.steps:
            bound = rec.resolve_to_action_step(node_map=node_map, active_window=active_window)
            if bound is None:
                return None  # Drift detected — fall back cleanly to LLM!
            step, matched_node = bound
            resolved_steps.append(step)
            if matched_node is not None and matched_node.id not in req_hashes:
                req_ids.append(matched_node.id)
                req_hashes[matched_node.id] = matched_node.signature()

        pre_exe = None if skill.starts_with_open_app else (skill.exe or active_window.exe or None)
        return ActionBatch(
            epoch=epoch,
            mode="act",
            speech=f"Replaying learned skill: {skill.goal}",
            preconditions=BatchPreconditions(
                exe=pre_exe,
                require_ids=tuple(req_ids),
                require_hashes=req_hashes,
            ),
            actions=tuple(resolved_steps),
        )

    def record_outcome(self, skill_id: str, *, success: bool, elapsed_ms: float = 0.0) -> None:
        now_ts = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT success_count, fail_count, avg_ms FROM skills WHERE skill_id = ?",
                (skill_id,),
            ).fetchone()
            if row is None:
                return
            succ = int(row["success_count"])
            fail = int(row["fail_count"])
            avg = float(row["avg_ms"])
            if success:
                succ += 1
                avg = ((avg * (succ - 1)) + elapsed_ms) / succ if elapsed_ms > 0 else avg
            else:
                fail += 1
            self._conn.execute(
                """
                UPDATE skills
                SET success_count = ?, fail_count = ?, avg_ms = ?, last_used_ts = ?
                WHERE skill_id = ?
                """,
                (succ, fail, avg, now_ts, skill_id),
            )
            self._conn.commit()

    def search_anchors(self, query: str = "", *, exe: str = "", limit: int = 10) -> list[AppAnchor]:
        clean_exe = exe.strip().lower()
        q_tokens = normalize_tokens(query)
        with self._lock:
            if clean_exe:
                rows = self._conn.execute(
                    "SELECT * FROM app_anchors WHERE exe = ? ORDER BY hits DESC, last_seen_ts DESC",
                    (clean_exe,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM app_anchors ORDER BY hits DESC, last_seen_ts DESC"
                ).fetchall()

        out: list[tuple[float, AppAnchor]] = []
        for row in rows:
            anc = AppAnchor(
                anchor_id=str(row["anchor_id"]),
                exe=str(row["exe"]),
                label=str(row["label"]),
                role=str(row["role"]),
                rel_x=float(row["rel_x"]),
                rel_y=float(row["rel_y"]),
                rel_w=float(row["rel_w"]),
                rel_h=float(row["rel_h"]),
                src=str(row["src"]),
                hits=int(row["hits"]),
                last_seen_ts=int(row["last_seen_ts"]),
            )
            if not q_tokens:
                out.append((1.0, anc))
            else:
                sim = _token_similarity(q_tokens, tuple(str(row["label_tokens"]).split()))
                if sim > 0.0:
                    out.append((sim, anc))

        out.sort(key=lambda pair: (pair[0], pair[1].hits, pair[1].last_seen_ts), reverse=True)
        return [anc for _, anc in out[: max(1, limit)]]

    def format_hints(
        self,
        goal: str,
        *,
        exe: str = "",
        active_window: ActiveWindow | None = None,
        limit: int = 3,
    ) -> dict[str, Any]:
        """Compact memory context injected into BrainRouter when a goal needs LLM planning."""
        skills = self.search_skills(goal, exe=exe, limit=limit)
        anchors = self.search_anchors(goal, exe=exe, limit=5) if exe else []
        hints: dict[str, Any] = {}
        if skills:
            hints["similar_skills"] = [
                {
                    "goal": s.goal,
                    "exe": s.exe,
                    "steps": [
                        {
                            k: v
                            for k, v in st.to_dict().items()
                            if k in ("op", "target_name", "target_role", "app", "keys", "rel_x", "rel_y")
                        }
                        for st in s.steps[:6]
                    ],
                }
                for s in skills
                if s.score >= 0.35
            ]
        if anchors:
            hints["known_anchors"] = [a.to_dict(active_window=active_window) for a in anchors]
        if self.gorus is not None and self.gorus.available:
            notes = self.gorus.search(goal, limit=min(3, limit))
            if notes:
                hints["gorus_notes"] = notes
        return {k: v for k, v in hints.items() if v}

    def list_skills(self, *, limit: int = 50) -> list[LearnedSkill]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM skills ORDER BY last_used_ts DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
        return [self._row_to_skill(r) for r in rows]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            s_cnt = int(self._conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0])
            a_cnt = int(self._conn.execute("SELECT COUNT(*) FROM app_anchors").fetchone()[0])
            hits = int(
                self._conn.execute("SELECT COALESCE(SUM(success_count), 0) FROM skills").fetchone()[0]
            )
        return {
            "skills": s_cnt,
            "anchors": a_cnt,
            "total_successes": hits,
            "gorus_enabled": bool(self.gorus is not None and self.gorus.available),
        }

    def delete_skill(self, skill_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM skills WHERE skill_id = ?", (skill_id.strip(),))
            self._conn.commit()
            return cur.rowcount > 0

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM skills")
            self._conn.execute("DELETE FROM app_anchors")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
