"""Unit tests for UiaDeltaDiffer full/diff transitions, ID stability, and sensitive tagging."""

from __future__ import annotations

from hyperdive.protocol import ActiveWindow, Rect
from hyperdive.uia import RawUiElement, UiaDeltaDiffer, is_sensitive_field


def test_sensitive_field_detection() -> None:
    assert is_sensitive_field("Enter code", "txt1", is_password=True)
    assert is_sensitive_field("OpenAI API Key", "", is_password=False)
    assert is_sensitive_field("Search", "password_input", is_password=False)
    assert not is_sensitive_field("Save changes", "btnSave", is_password=False)


def test_uia_delta_differ_full_diff_and_window_switch() -> None:
    differ = UiaDeltaDiffer()
    win_chrome = ActiveWindow("Settings", "chrome.exe", Rect(0, 0, 1920, 1040), hwnd=101)
    win_code = ActiveWindow("app.py", "code.exe", Rect(0, 0, 1920, 1040), hwnd=202)

    # First pass on Chrome -> mode="full"
    d1 = differ.diff(
        epoch=1,
        screen=(1920, 1080),
        active_window=win_chrome,
        elements=[
            RawUiElement("rt:1", "Button", "Save", Rect(100, 100, 80, 30)),
            RawUiElement("rt:2", "Edit", "API Key", Rect(100, 150, 200, 30), sensitive=True, focused=True),
        ],
    )
    assert d1.mode == "full"
    assert len(d1.added) == 2
    assert d1.removed == []
    assert d1.focused_id == d1.added[1].id
    save_id = d1.added[0].id
    key_id = d1.added[1].id

    # Second pass on Chrome: Save unchanged, API Key removed, Cancel added -> mode="diff"
    d2 = differ.diff(
        epoch=2,
        screen=(1920, 1080),
        active_window=win_chrome,
        elements=[
            RawUiElement("rt:1", "Button", "Save", Rect(100, 100, 80, 30)),
            RawUiElement("rt:3", "Button", "Cancel", Rect(200, 100, 80, 30), focused=True),
        ],
    )
    assert d2.mode == "diff"
    assert [n.name for n in d2.added] == ["Cancel"]
    assert d2.removed == [key_id]
    assert d2.focused_id == d2.added[0].id

    # Third pass: Save moves position -> retains same ID!
    d3 = differ.diff(
        epoch=3,
        screen=(1920, 1080),
        active_window=win_chrome,
        elements=[
            RawUiElement("rt:1", "Button", "Save", Rect(120, 100, 80, 30)),
            RawUiElement("rt:3", "Button", "Cancel", Rect(200, 100, 80, 30)),
        ],
    )
    assert d3.mode == "diff"
    assert len(d3.added) == 1
    assert d3.added[0].id == save_id
    assert d3.removed == []

    # Switch active window -> forces mode="full" with no stale removals
    d4 = differ.diff(
        epoch=4,
        screen=(1920, 1080),
        active_window=win_code,
        elements=[RawUiElement("rt:9", "TabItem", "app.py", Rect(10, 10, 100, 28))],
    )
    assert d4.mode == "full"
    assert len(d4.added) == 1
    assert d4.removed == []
