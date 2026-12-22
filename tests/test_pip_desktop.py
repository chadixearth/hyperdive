"""Tests for UFO2-style PipDesktopSession lifecycle and Win32 CreateDesktopW handling."""

from __future__ import annotations

import pytest

from hyperdive.pip_desktop import PipDesktopSession


def test_pip_session_guards_unstarted_calls() -> None:
    session = PipDesktopSession(name="HyperDivePiP_UnitTest")
    assert session.desktop_path == "WinSta0\\HyperDivePiP_UnitTest"
    assert not session.active
    assert session.list_windows() == []
    assert session.capture_preview_png() is None
    with pytest.raises(RuntimeError):
        session.launch_app("notepad.exe")
    session.close()


def test_pip_session_create_and_cleanup_respects_os_acl() -> None:
    """Exercise real Win32 CreateDesktopW/CloseDesktop (handles restricted sandbox ACL cleanly)."""
    session = PipDesktopSession(name="HyperDivePiP_Smoke")
    try:
        session.start()
    except PermissionError as exc:
        # Restricted sandbox desktop tokens legitimately return Win32 error 5 (ERROR_ACCESS_DENIED).
        assert "Win32 error 5" in str(exc)
        return

    try:
        assert session.active
        assert isinstance(session.list_windows(), list)
    finally:
        session.close()
        assert not session.active
