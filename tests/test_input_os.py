"""Unit tests for Win32 coordinate normalization, VK mapping, and safe hotkey release ordering."""

from __future__ import annotations

import pytest

from hyperdive.input_os import (
    KEYEVENTF_KEYUP,
    Win32InputDriver,
    normalize_virtual_coords,
    resolve_vk,
    split_open_app_target,
)


def test_virtual_coord_normalization_single_and_multimonitor() -> None:
    assert normalize_virtual_coords(0, 0, vx=0, vy=0, vw=1920, vh=1080) == (0, 0)
    assert normalize_virtual_coords(1919, 1079, vx=0, vy=0, vw=1920, vh=1080) == (65535, 65535)
    # Left secondary monitor at x=-1920..0, total width 3840
    nx, ny = normalize_virtual_coords(-1920, 0, vx=-1920, vy=0, vw=3840, vh=1080)
    assert (nx, ny) == (0, 0)
    nx_mid, _ = normalize_virtual_coords(0, 540, vx=-1920, vy=0, vw=3840, vh=1080)
    assert 32700 <= nx_mid <= 32850


def test_resolve_vk_supports_common_keys_and_rejects_unknown() -> None:
    assert resolve_vk("ctrl") == 0x11
    assert resolve_vk("enter") == 0x0D
    assert resolve_vk("a") == ord("A")
    assert resolve_vk("7") == ord("7")
    assert resolve_vk("f5") == 0x74
    with pytest.raises(ValueError):
        resolve_vk("nonexistent_key_xyz")


def test_hotkey_releases_modifiers_in_reverse_order() -> None:
    driver = Win32InputDriver()
    recorded: list[tuple[int, int]] = []

    def fake_send(items) -> None:
        for item in items:
            recorded.append((int(item.u.ki.wVk), int(item.u.ki.dwFlags)))

    driver._send = fake_send  # type: ignore[method-assign]
    driver.hotkey(["ctrl", "shift", "k"])

    assert recorded == [
        (0x11, 0),
        (0x10, 0),
        (ord("K"), 0),
        (ord("K"), KEYEVENTF_KEYUP),
        (0x10, KEYEVENTF_KEYUP),
        (0x11, KEYEVENTF_KEYUP),
    ]


def test_split_open_app_target_handles_exe_with_url_and_uris() -> None:
    assert split_open_app_target("notepad.exe") == ("notepad.exe", None)
    assert split_open_app_target("https://www.youtube.com/results?search_query=MrBeast") == (
        "https://www.youtube.com/results?search_query=MrBeast",
        None,
    )
    assert split_open_app_target("chrome.exe youtube.com/results?search_query=MrBeast") == (
        "chrome.exe",
        "https://youtube.com/results?search_query=MrBeast",
    )
    assert split_open_app_target("chrome.exe https://example.com --new-window") == (
        "chrome.exe",
        "https://example.com --new-window",
    )
    assert split_open_app_target("youtube.com/watch?v=123") == ("https://youtube.com/watch?v=123", None)
    assert split_open_app_target("camera") == ("microsoft.windows.camera:", None)
    assert split_open_app_target("Windows Camera") == ("microsoft.windows.camera:", None)
    assert split_open_app_target("settings") == ("ms-settings:", None)
    assert split_open_app_target("paint") == ("mspaint.exe", None)
    assert split_open_app_target("chrome youtube.com") == ("chrome.exe", "https://youtube.com")
    with pytest.raises(ValueError):
        split_open_app_target("   ")
