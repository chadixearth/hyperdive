"""Deterministic <5ms Local Reflex Engine for auto-skipping ads & dismissing benign modals.

Runs entirely locally on HyperDive's event-driven Tier-0 UIA tree (0 LLM calls,
~0% idle CPU) with strict safety boundaries:

- Never clicks window title-bar or browser tab Close buttons (top-chrome exclusion).
- Never clicks bare ambiguous "Close" labels (only explicit modal/ad/popup labels).
- Never clicks countdown text like "Skip in 5" (only actionable Skip buttons).
- Never acts on sensitive/password/banking windows (`PrivacyMask`).
- Pre-checks `SafetyPolicy` so irreversible buttons (`Pay`, `Delete`, `Allow`, `Install`)
  are NEVER auto-clicked — even if a page tries to disguise them with "Skip".
- Executes every click through `SpeculativeExecutor` (honoring Tutor Mode, EpochClock,
  Confirm Gate, and physical mouse / double-Esc kill-switch).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import threading
import time
from typing import Any, Callable, Literal

from hyperdive.dpi import get_foreground_window_info
from hyperdive.executor import BatchExecutionResult, SpeculativeExecutor
from hyperdive.memory import is_sensitive_window
from hyperdive.policy import PolicyDecision, SafetyPolicy
from hyperdive.protocol import (
    ActionBatch,
    ActionOp,
    ActionStep,
    ActiveWindow,
    BatchPreconditions,
    ControlMode,
    ScreenDelta,
    UiNode,
)

BROWSER_EXES: frozenset[str] = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "brave.exe",
        "firefox.exe",
        "opera.exe",
        "vivaldi.exe",
        "arc.exe",
    }
)

IGNORED_WINDOW_TITLES: tuple[str, ...] = (
    "hyperdive companion",
    "hyperdive spotlight",
)

# Minimum vertical offset from active_window top to exclude OS title bars,
# address bars, and browser tab strips (prevents closing tabs or windows).
TOP_CHROME_MARGIN_PX: int = 95

_COUNTDOWN_RE = re.compile(r"\bskip\s+(?:ad\s+|ads\s+)?in\s+\d", re.IGNORECASE)
_SPACE_PUNCT_RE = re.compile(r"[\s\u00a0]+")
_TRIM_EDGE_RE = re.compile(r"^[\s\W_]+|[\s\W_]+$")


def _normalize_label(text: str) -> str:
    cleaned = _SPACE_PUNCT_RE.sub(" ", text.strip().lower())
    return _TRIM_EDGE_RE.sub("", cleaned)


@dataclass(frozen=True, slots=True)
class ReflexRule:
    """Single deterministic local UI reflex matcher."""

    name: str
    category: Literal["ads", "modals", "cookies", "custom"]
    exact_labels: frozenset[str]
    roles: frozenset[str] = frozenset({"Button", "Hyperlink", "Text"})
    exes: frozenset[str] = frozenset()  # empty => any non-sensitive app
    contains_labels: tuple[str, ...] = ()
    allow_top_chrome: bool = False


DEFAULT_AD_RULE = ReflexRule(
    name="skip_ad",
    category="ads",
    exes=BROWSER_EXES,
    roles=frozenset({"Button", "Hyperlink", "Text"}),
    exact_labels=frozenset(
        {
            "skip",
            "skip ad",
            "skip ads",
            "skip this ad",
            "skip trial",
            "skip intro",
            "skip recap",
        }
    ),
)

DEFAULT_MODAL_RULE = ReflexRule(
    name="dismiss_modal",
    category="modals",
    exes=frozenset(),
    roles=frozenset({"Button", "Hyperlink"}),
    exact_labels=frozenset(
        {
            "no thanks",
            "no, thanks",
            "not now",
            "maybe later",
            "skip for now",
            "got it",
            "dismiss",
            "dismiss notification",
            "continue without signing in",
            "stay signed out",
            "close ad",
            "close dialog",
            "close modal",
            "close popup",
            "close overlay",
        }
    ),
)

DEFAULT_COOKIE_RULE = ReflexRule(
    name="dismiss_cookies",
    category="cookies",
    exes=BROWSER_EXES,
    roles=frozenset({"Button", "Hyperlink"}),
    exact_labels=frozenset(
        {
            "reject all",
            "decline all",
            "decline",
            "accept essential",
            "only essential cookies",
            "necessary cookies only",
            "use necessary cookies only",
        }
    ),
)


@dataclass(slots=True)
class ReflexConfig:
    """Toggleable policy for local auto-skip and modal-dismiss reflexes."""

    skip_ads: bool = True
    dismiss_modals: bool = True
    dismiss_cookies: bool = False
    cooldown_ms: float = 1500.0
    custom_rules: tuple[ReflexRule, ...] = ()

    def active_rules(self) -> tuple[ReflexRule, ...]:
        rules: list[ReflexRule] = []
        if self.skip_ads:
            rules.append(DEFAULT_AD_RULE)
        if self.dismiss_modals:
            rules.append(DEFAULT_MODAL_RULE)
        if self.dismiss_cookies:
            rules.append(DEFAULT_COOKIE_RULE)
        rules.extend(self.custom_rules)
        return tuple(rules)


@dataclass(frozen=True, slots=True)
class ReflexMatch:
    """Verified safe target matched by a local reflex rule."""

    rule: ReflexRule
    node: UiNode
    active_window: ActiveWindow


@dataclass(slots=True)
class ReflexActionResult:
    """Outcome of one local reflex scan/act cycle."""

    matched: bool
    executed: bool
    rule_name: str = ""
    target_name: str = ""
    elapsed_ms: float = 0.0
    halted_reason: str = ""
    execution: BatchExecutionResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched": self.matched,
            "executed": self.executed,
            "rule_name": self.rule_name,
            "target_name": self.target_name,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "halted_reason": self.halted_reason,
        }


class ReflexEngine:
    """Sub-5ms deterministic matcher + safety-gated executor for ads and benign modals."""

    def __init__(
        self,
        config: ReflexConfig | None = None,
        *,
        policy: SafetyPolicy | None = None,
    ) -> None:
        self.config = config or ReflexConfig()
        self._policy = policy or SafetyPolicy()
        self._lock = threading.Lock()
        self._cooldowns: dict[tuple[str, str, str], float] = {}

    def _is_on_cooldown(self, key: tuple[str, str, str], now_s: float) -> bool:
        with self._lock:
            prev = self._cooldowns.get(key)
        if prev is None:
            return False
        return (now_s - prev) * 1000.0 < self.config.cooldown_ms

    def _mark_fired(self, key: tuple[str, str, str], now_s: float) -> None:
        with self._lock:
            self._cooldowns[key] = now_s

    def reset_cooldowns(self) -> None:
        with self._lock:
            self._cooldowns.clear()

    def find_match(
        self,
        delta: ScreenDelta,
        *,
        node_map: dict[int, UiNode] | None = None,
        now_s: float | None = None,
    ) -> ReflexMatch | None:
        """Inspect visible UI nodes and return the highest-priority safe reflex match (or None)."""
        win = delta.active_window
        if is_sensitive_window(win):
            return None
        title_l = win.title.lower()
        if any(tag in title_l for tag in IGNORED_WINDOW_TITLES):
            return None

        ts = time.perf_counter() if now_s is None else now_s
        exe_l = win.exe.lower()
        nodes = list(node_map.values()) if node_map else list(delta.added)
        if not nodes:
            return None

        rules = self.config.active_rules()
        for rule in rules:
            if rule.exes and exe_l not in rule.exes:
                continue
            for node in nodes:
                if node.sensitive or node.rect.is_empty:
                    continue
                if rule.roles and node.role not in rule.roles:
                    continue
                # Never click browser tabs, address bar, or OS window frame Close/Minimize buttons!
                if not rule.allow_top_chrome and not win.rect.is_empty:
                    if node.rect.y < win.rect.y + TOP_CHROME_MARGIN_PX:
                        continue

                raw_name = node.name.strip()
                if not raw_name or len(raw_name) > 64:
                    continue
                if _COUNTDOWN_RE.search(raw_name):
                    continue

                norm = _normalize_label(raw_name)
                if not norm:
                    continue

                matched_label = norm in rule.exact_labels
                if not matched_label and rule.contains_labels:
                    matched_label = any(sub in norm for sub in rule.contains_labels)
                if not matched_label:
                    continue

                # Hardcoded SafetyPolicy pre-check: NEVER auto-click anything requiring confirmation!
                probe_step = ActionStep(op=ActionOp.CLICK, id=node.id, label=raw_name[:28])
                check = self._policy.evaluate(
                    probe_step,
                    target_node=node,
                    active_window=win,
                    control_mode=ControlMode.CONTROL,
                )
                if check.decision != PolicyDecision.ALLOW:
                    continue

                cd_key = (exe_l, norm, rule.name)
                if self._is_on_cooldown(cd_key, ts):
                    continue

                return ReflexMatch(rule=rule, node=node, active_window=win)

        return None

    def build_action_batch(self, match: ReflexMatch, *, epoch: int) -> ActionBatch:
        node = match.node
        win = match.active_window
        badge = f"Auto {match.rule.name}: {node.name[:20]}"
        return ActionBatch(
            epoch=epoch,
            mode="act",
            speech=badge,
            preconditions=BatchPreconditions(
                exe=win.exe or None,
                require_ids=(node.id,),
                require_hashes={node.id: node.signature()},
            ),
            actions=(
                ActionStep(op=ActionOp.HIGHLIGHT, id=node.id, label=badge[:28], ms=0),
                ActionStep(op=ActionOp.CLICK, id=node.id, button="left", label=node.name[:28]),
            ),
        )

    def execute_match(
        self,
        match: ReflexMatch,
        *,
        epoch: int,
        node_map: dict[int, UiNode],
        executor: SpeculativeExecutor,
        control_mode: ControlMode,
        now_s: float | None = None,
    ) -> ReflexActionResult:
        t0 = time.perf_counter()
        ts = t0 if now_s is None else now_s
        batch = self.build_action_batch(match, epoch=epoch)
        res = executor.execute_batch(
            batch,
            node_map=node_map,
            active_window=match.active_window,
            control_mode=control_mode,
            skip_highlight_sleep=True,
        )
        cd_key = (match.active_window.exe.lower(), _normalize_label(match.node.name), match.rule.name)
        self._mark_fired(cd_key, ts)
        executed = res.completed and control_mode == ControlMode.CONTROL and any(
            o.op == ActionOp.CLICK and o.status == "executed" for o in res.outcomes
        )
        return ReflexActionResult(
            matched=True,
            executed=executed,
            rule_name=match.rule.name,
            target_name=match.node.name,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            halted_reason=res.halted_reason,
            execution=res,
        )


class ReflexGuard:
    """Lightweight event-driven background watcher that skips ads & dismisses modals automatically."""

    def __init__(
        self,
        *,
        perception: Any,
        executor: SpeculativeExecutor,
        get_control_mode: Callable[[], ControlMode],
        engine: ReflexEngine | None = None,
        on_action: Callable[[ReflexActionResult], None] | None = None,
        poll_interval_s: float = 0.45,
    ) -> None:
        self._perception = perception
        self._executor = executor
        self._get_control_mode = get_control_mode
        self.engine = engine or ReflexEngine()
        self._on_action = on_action
        self._poll_interval_s = max(0.15, poll_interval_s)

        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._active = False
        self._triggered_count = 0
        self._last_action: dict[str, Any] | None = None

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": self._active,
                "skip_ads": self.engine.config.skip_ads,
                "dismiss_modals": self.engine.config.dismiss_modals,
                "dismiss_cookies": self.engine.config.dismiss_cookies,
                "triggered_count": self._triggered_count,
                "last_action": dict(self._last_action) if self._last_action else None,
            }

    def scan_once(self) -> ReflexActionResult:
        step = self._perception.step(force_full=True, update_hud=False)
        node_map = {n.id: n for n in step.delta.added}
        match = self.engine.find_match(step.delta, node_map=node_map)
        if match is None:
            return ReflexActionResult(matched=False, executed=False)
        res = self.engine.execute_match(
            match,
            epoch=step.delta.epoch,
            node_map=node_map,
            executor=self._executor,
            control_mode=self._get_control_mode(),
        )
        with self._lock:
            if res.matched:
                self._triggered_count += 1
                self._last_action = res.to_dict()
        if self._on_action is not None:
            self._on_action(res)
        return res

    def watch_for(
        self,
        duration_s: float = 15.0,
        *,
        max_triggers: int = 3,
    ) -> list[dict[str, Any]]:
        """Synchronously watch the active window for up to `duration_s` and auto-dismiss matches."""
        deadline = time.perf_counter() + max(0.2, min(60.0, float(duration_s)))
        actions: list[dict[str, Any]] = []
        last_hwnd = 0
        last_ver = -1
        last_scan_at = 0.0

        while time.perf_counter() < deadline and len(actions) < max(1, max_triggers):
            win = get_foreground_window_info()
            events = getattr(getattr(self._perception, "uia", None), "_events", None)
            cur_ver = events.version_for(win.hwnd) if (events is not None and win.hwnd) else -1
            now = time.perf_counter()
            changed = (win.hwnd != last_hwnd) or (cur_ver != last_ver) or ((now - last_scan_at) >= self._poll_interval_s)
            if changed:
                last_hwnd = win.hwnd
                last_ver = cur_ver
                last_scan_at = now
                res = self.scan_once()
                if res.matched:
                    actions.append(res.to_dict())
            time.sleep(0.08)
        return actions

    def start(self) -> None:
        with self._lock:
            if self._active:
                return
            self._stop_ev.clear()
            self._active = True
        self._thread = threading.Thread(target=self._loop, name="hyperdive-reflex-guard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        with self._lock:
            self._active = False
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _loop(self) -> None:
        last_hwnd = 0
        last_ver = -1
        last_scan_at = 0.0
        while not self._stop_ev.is_set():
            try:
                win = get_foreground_window_info()
                events = getattr(getattr(self._perception, "uia", None), "_events", None)
                cur_ver = events.version_for(win.hwnd) if (events is not None and win.hwnd) else -1
                now = time.perf_counter()
                if (
                    win.hwnd != last_hwnd
                    or cur_ver != last_ver
                    or (now - last_scan_at) >= self._poll_interval_s
                ):
                    last_hwnd = win.hwnd
                    last_ver = cur_ver
                    last_scan_at = now
                    self.scan_once()
            except Exception:
                pass
            self._stop_ev.wait(timeout=0.12)
