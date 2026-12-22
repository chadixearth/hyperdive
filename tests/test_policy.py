"""Unit tests for hardcoded client-side SafetyPolicy and Confirm Gate triggers."""

from __future__ import annotations

import pytest

from hyperdive.policy import PolicyDecision, SafetyPolicy
from hyperdive.protocol import ActionOp, ActionStep, ActiveWindow, ControlMode, Rect, UiNode


def _win(title: str = "Settings — Chrome", exe: str = "chrome.exe") -> ActiveWindow:
    return ActiveWindow(title=title, exe=exe, rect=Rect(0, 0, 1920, 1040), hwnd=10)


def test_tutor_mode_converts_mutating_ops_to_highlight_only() -> None:
    policy = SafetyPolicy()
    node = UiNode(1, "Button", "Save changes", Rect(100, 100, 100, 32))

    res_click = policy.evaluate(
        ActionStep(op=ActionOp.CLICK, id=1),
        target_node=node,
        active_window=_win(),
        control_mode=ControlMode.TUTOR,
    )
    assert res_click.decision == PolicyDecision.HIGHLIGHT_ONLY

    res_hl = policy.evaluate(
        ActionStep(op=ActionOp.HIGHLIGHT, id=1),
        target_node=node,
        active_window=_win(),
        control_mode=ControlMode.TUTOR,
    )
    assert res_hl.decision == PolicyDecision.ALLOW


@pytest.mark.parametrize(
    "label",
    [
        "Pay now",
        "Proceed to Checkout",
        "Delete permanently",
        "Send email",
        "Publish post",
        "Place order",
        "Uninstall app",
        "Transfer $500",
    ],
)
def test_irreversible_keywords_require_confirm_gate(label: str) -> None:
    policy = SafetyPolicy()
    node = UiNode(2, "Button", label, Rect(100, 100, 140, 36))
    res = policy.evaluate(
        ActionStep(op=ActionOp.CLICK, id=2),
        target_node=node,
        active_window=_win(),
        control_mode=ControlMode.CONTROL,
    )
    assert res.decision == PolicyDecision.CONFIRM_REQUIRED
    assert res.matched_rule.startswith("keyword:")


def test_sensitive_nodes_windows_elevated_and_destructive_shell_require_confirm() -> None:
    policy = SafetyPolicy()

    # Password / sensitive node
    pw_node = UiNode(3, "Edit", "Master Secret", Rect(100, 100, 200, 32), sensitive=True)
    assert (
        policy.evaluate(
            ActionStep(op=ActionOp.TYPE, id=3, text="abc"),
            target_node=pw_node,
            active_window=_win(),
            control_mode=ControlMode.CONTROL,
        ).decision
        == PolicyDecision.CONFIRM_REQUIRED
    )

    # Password manager / banking window
    assert (
        policy.evaluate(
            ActionStep(op=ActionOp.CLICK, x=200, y=200),
            target_node=None,
            active_window=_win("Vault", "1password.exe"),
            control_mode=ControlMode.CONTROL,
        ).decision
        == PolicyDecision.CONFIRM_REQUIRED
    )

    # UAC / elevated tool
    assert (
        policy.evaluate(
            ActionStep(op=ActionOp.CLICK, x=500, y=500),
            target_node=None,
            active_window=_win("User Account Control", "consent.exe"),
            control_mode=ControlMode.CONTROL,
        ).decision
        == PolicyDecision.CONFIRM_REQUIRED
    )

    # Destructive terminal command
    assert (
        policy.evaluate(
            ActionStep(op=ActionOp.TYPE, text="Remove-Item -Recurse -Force C:\\temp"),
            target_node=None,
            active_window=_win("Windows PowerShell", "powershell.exe"),
            control_mode=ControlMode.CONTROL,
        ).decision
        == PolicyDecision.CONFIRM_REQUIRED
    )

    # Dangerous hotkey (Shift+Delete)
    assert (
        policy.evaluate(
            ActionStep(op=ActionOp.HOTKEY, keys=("shift", "delete")),
            target_node=None,
            active_window=_win("Files", "explorer.exe"),
            control_mode=ControlMode.CONTROL,
        ).decision
        == PolicyDecision.CONFIRM_REQUIRED
    )


def test_benign_control_actions_allowed() -> None:
    policy = SafetyPolicy()
    node = UiNode(4, "Button", "Save changes", Rect(100, 100, 120, 34))
    res = policy.evaluate(
        ActionStep(op=ActionOp.CLICK, id=4),
        target_node=node,
        active_window=_win("Settings — Chrome", "chrome.exe"),
        control_mode=ControlMode.CONTROL,
    )
    assert res.decision == PolicyDecision.ALLOW
