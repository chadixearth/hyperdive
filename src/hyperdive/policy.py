"""Hardcoded client-side safety policy and native Win32 Confirm Gate (zero trust in LLM)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from enum import StrEnum
import re
from typing import Callable

from hyperdive.capture import PrivacyMask
from hyperdive.protocol import ActionOp, ActionStep, ActiveWindow, ControlMode, UiNode

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
_user32.MessageBoxW.restype = ctypes.c_int

MB_YESNO = 0x00000004
MB_ICONWARNING = 0x00000030
MB_DEFBUTTON2 = 0x00000100  # Default to "No" so accidental Enter never confirms!
MB_TOPMOST = 0x00040000
MB_SETFOREGROUND = 0x00010000
IDYES = 6

READONLY_OPS: frozenset[ActionOp] = frozenset(
    {ActionOp.HIGHLIGHT, ActionOp.WAIT_UI_CHANGE, ActionOp.DONE, ActionOp.ASK_USER}
)

# Irreversible or high-blast-radius action keywords (word-boundary matched, outside the LLM).
IRREVERSIBLE_KEYWORDS: tuple[str, ...] = (
    "pay",
    "pay now",
    "buy",
    "buy now",
    "checkout",
    "place order",
    "purchase",
    "confirm payment",
    "delete",
    "remove",
    "permanently",
    "transfer",
    "wire",
    "send",
    "publish",
    "submit order",
    "uninstall",
    "format",
    "wipe",
    "factory reset",
    "run as administrator",
    "elevate",
    "grant access",
    "authorize",
)

ELEVATED_OR_SYSTEM_EXES: frozenset[str] = frozenset(
    {
        "consent.exe",
        "credentialuibroker.exe",
        "regedit.exe",
        "diskpart.exe",
        "format.com",
        "mmc.exe",
        "taskmgr.exe",
    }
)

SHELL_EXES: frozenset[str] = frozenset(
    {"powershell.exe", "pwsh.exe", "cmd.exe", "windowsterminal.exe", "wt.exe"}
)

DESTRUCTIVE_SHELL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\brm\s+-[a-z]*r[a-z]*f\b", re.IGNORECASE),
    re.compile(r"\bremove-item\b.*(-recurse|-force)", re.IGNORECASE),
    re.compile(r"\bdel\s+/[sqf]", re.IGNORECASE),
    re.compile(r"\brmdir\s+/s", re.IGNORECASE),
    re.compile(r"\bformat\s+[a-z]:", re.IGNORECASE),
    re.compile(r"\breg\s+delete\b", re.IGNORECASE),
    re.compile(r"\bshutdown\b", re.IGNORECASE),
    re.compile(r"\bbcdedit\b", re.IGNORECASE),
    re.compile(r"\bdrop\s+(database|table)\b", re.IGNORECASE),
    re.compile(r"\bgit\s+push\b.*--force", re.IGNORECASE),
    re.compile(r"\bstart-process\b.*-verb\s+runas", re.IGNORECASE),
)

DANGEROUS_HOTKEYS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"shift", "delete"}),
        frozenset({"ctrl", "alt", "delete"}),
        frozenset({"win", "r"}),
    }
)

_KEYWORD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (kw, re.compile(rf"(?<!\w){re.escape(kw)}(?!\w)", re.IGNORECASE))
    for kw in IRREVERSIBLE_KEYWORDS
)


class PolicyDecision(StrEnum):
    ALLOW = "allow"
    HIGHLIGHT_ONLY = "highlight_only"
    CONFIRM_REQUIRED = "confirm_required"
    BLOCK = "block"


@dataclass(frozen=True, slots=True)
class PolicyCheckResult:
    decision: PolicyDecision
    reason: str
    matched_rule: str = ""
    summary: str = ""


ConfirmCallback = Callable[[PolicyCheckResult], bool]


def native_confirm_dialog(result: PolicyCheckResult) -> bool:
    """Display a topmost Win32 confirmation dialog defaulting to No (`MB_DEFBUTTON2`)."""
    body = (
        f"HyperDive Safety Gate intercepted a sensitive or irreversible action:\n\n"
        f"Action: {result.summary}\n"
        f"Rule: {result.reason}\n\n"
        f"Allow this action to proceed?"
    )
    choice = _user32.MessageBoxW(
        0,
        body,
        "HyperDive Safety Confirm Gate",
        MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_TOPMOST | MB_SETFOREGROUND,
    )
    return int(choice) == IDYES


class SafetyPolicy:
    """Deterministic client-side safety policy evaluated before every OS action."""

    def __init__(self, privacy_mask: PrivacyMask | None = None) -> None:
        self._privacy = privacy_mask or PrivacyMask()

    def evaluate(
        self,
        step: ActionStep,
        *,
        target_node: UiNode | None,
        active_window: ActiveWindow,
        control_mode: ControlMode,
    ) -> PolicyCheckResult:
        summary = self._describe_step(step, target_node, active_window)

        # Read-only annotations and waits are always safe.
        if step.op in READONLY_OPS:
            return PolicyCheckResult(PolicyDecision.ALLOW, "read-only operation", summary=summary)

        # Rule 1: Default Tutor Mode NEVER sends mouse or keyboard input.
        if control_mode == ControlMode.TUTOR:
            return PolicyCheckResult(
                PolicyDecision.HIGHLIGHT_ONLY,
                "Tutor Mode active (read-only); press Ctrl+Shift+A to enable Control Mode",
                matched_rule="tutor_mode",
                summary=summary,
            )

        # Rule 2: Hardcoded dangerous apps / UAC / elevated system tools.
        exe = active_window.exe.lower()
        if exe in ELEVATED_OR_SYSTEM_EXES:
            return PolicyCheckResult(
                PolicyDecision.CONFIRM_REQUIRED,
                f"target window is elevated/system process ({exe})",
                matched_rule=f"exe:{exe}",
                summary=summary,
            )

        if step.op == ActionOp.OPEN_APP:
            app_lower = step.app.lower()
            if any(bad in app_lower for bad in ("powershell", "cmd", "regedit", "diskpart", "format", "runas")):
                return PolicyCheckResult(
                    PolicyDecision.CONFIRM_REQUIRED,
                    f"launching shell/admin application ({step.app})",
                    matched_rule="open_app:privileged",
                    summary=summary,
                )

        # Rule 3: Sensitive target control (password/API key/CVV) or sensitive window (password manager/banking).
        if target_node is not None and target_node.sensitive:
            return PolicyCheckResult(
                PolicyDecision.CONFIRM_REQUIRED,
                f"target control '{target_node.name or target_node.role}' is marked sensitive/password",
                matched_rule="sensitive_node",
                summary=summary,
            )

        if self._privacy.is_sensitive(active_window):
            return PolicyCheckResult(
                PolicyDecision.CONFIRM_REQUIRED,
                f"active window '{active_window.title}' ({exe}) is sensitive/protected",
                matched_rule="sensitive_window",
                summary=summary,
            )

        # Rule 4: Dangerous hotkeys (e.g., Shift+Delete permanent delete, Win+R).
        if step.op == ActionOp.HOTKEY and step.keys:
            key_set = frozenset(k.lower() for k in step.keys)
            if key_set in DANGEROUS_HOTKEYS:
                return PolicyCheckResult(
                    PolicyDecision.CONFIRM_REQUIRED,
                    f"dangerous hotkey combination ({'+'.join(step.keys)})",
                    matched_rule="dangerous_hotkey",
                    summary=summary,
                )

        # Rule 5: Destructive shell commands typed into a terminal.
        if step.op == ActionOp.TYPE and exe in SHELL_EXES:
            for pat in DESTRUCTIVE_SHELL_PATTERNS:
                if pat.search(step.text):
                    return PolicyCheckResult(
                        PolicyDecision.CONFIRM_REQUIRED,
                        f"destructive command detected in terminal ({exe})",
                        matched_rule="destructive_shell",
                        summary=summary,
                    )

        # Rule 6: Irreversible UI keywords on target node name, action label, or app name.
        texts_to_check = [
            target_node.name if target_node is not None else "",
            step.label,
            step.app,
        ]
        # For clicks/submits also inspect window title for checkout/payment pages.
        if step.op in (ActionOp.CLICK, ActionOp.DOUBLE_CLICK, ActionOp.HOTKEY):
            texts_to_check.append(active_window.title)

        haystack = " | ".join(t for t in texts_to_check if t)
        for kw, pattern in _KEYWORD_PATTERNS:
            if pattern.search(haystack):
                return PolicyCheckResult(
                    PolicyDecision.CONFIRM_REQUIRED,
                    f"irreversible/sensitive keyword '{kw}' matched",
                    matched_rule=f"keyword:{kw}",
                    summary=summary,
                )

        return PolicyCheckResult(PolicyDecision.ALLOW, "passed safety policy", summary=summary)

    @staticmethod
    def _describe_step(step: ActionStep, node: UiNode | None, win: ActiveWindow) -> str:
        target = ""
        if node is not None:
            target = f" [{node.id}] {node.role} '{node.name}'"
        elif step.x is not None and step.y is not None:
            target = f" ({step.x}, {step.y})"
        elif step.text:
            target = f" '{step.text[:40]}'"
        elif step.keys:
            target = f" {'+'.join(step.keys)}"
        elif step.app:
            target = f" {step.app}"
        return f"{step.op.value}{target} in '{win.title or win.exe}'"
