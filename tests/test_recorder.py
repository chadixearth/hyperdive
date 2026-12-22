"""Tests for 'Show Me Once, Replay in 15ms' MacroRecorderStateMachine & privacy filters."""

from __future__ import annotations

from hyperdive.memory import ProceduralMemory
from hyperdive.protocol import ActionOp, ActiveWindow, Rect, UiNode
from hyperdive.recorder import MacroRecorderStateMachine


def test_macro_recorder_coalesces_double_click_typing_hotkeys_and_saves_to_memory() -> None:
    sm = MacroRecorderStateMachine()
    win = ActiveWindow("Notes — Chrome", "chrome.exe", Rect(100, 50, 1000, 600), hwnd=1)
    search_node = UiNode(10, "Edit", "Search", Rect(200, 100, 300, 36), src="uia", stable_key="search-box")

    # 1. Rapid double click on the Search box coalesces into one double_click.
    assert sm.on_click(x=250, y=118, button="left", active_window=win, node=search_node, now_s=1.00)
    assert sm.on_click(x=252, y=118, button="left", active_window=win, node=search_node, now_s=1.15)

    # 2. Typed characters coalesce + Backspace removes typo cleanly.
    for vk in (0x41, 0x49, 0x58, 0x08):  # 'a', 'i', 'x', Backspace -> "ai"
        sm.on_key(vk_code=vk, is_down=True, active_window=win)
        sm.on_key(vk_code=vk, is_down=False, active_window=win)

    # 3. Enter flushes typing and appends hotkey ["enter"].
    sm.on_key(vk_code=0x0D, is_down=True, active_window=win)
    sm.on_key(vk_code=0x0D, is_down=False, active_window=win)

    # 4. Ctrl+S records modifier hotkey chord.
    sm.on_key(vk_code=0xA2, is_down=True, active_window=win)
    sm.on_key(vk_code=0x53, is_down=True, active_window=win)
    sm.on_key(vk_code=0x53, is_down=False, active_window=win)
    sm.on_key(vk_code=0xA2, is_down=False, active_window=win)

    # 5. Clicks inside HyperDive Companion UI are ignored.
    hd_win = ActiveWindow("HyperDive Companion", "msedge.exe", Rect(0, 0, 900, 700), hwnd=2)
    assert not sm.on_click(x=400, y=400, button="left", active_window=hd_win, now_s=2.0)

    exe, _title, steps = sm.finalize()
    assert exe == "chrome.exe"
    assert [s.op for s in steps] == ["double_click", "type", "hotkey", "hotkey"]
    assert steps[0].target_name == "Search"
    assert steps[1].text == "ai"
    assert steps[2].keys == ("enter",)
    assert steps[3].keys == ("ctrl", "s")

    # Save directly into ProceduralMemory and build a live replay batch!
    mem = ProceduralMemory(":memory:")
    try:
        skill = mem.remember_skill(goal="Search AI in Chrome", exe=exe, steps=steps)
        assert skill is not None
        moved_win = ActiveWindow("Notes — Chrome", "chrome.exe", Rect(0, 0, 1920, 1080), hwnd=3)
        live_node = UiNode(77, "Edit", "Search", Rect(300, 140, 300, 36), src="uia", stable_key="search-box")
        batch = mem.build_replay_batch(skill, epoch=4, node_map={77: live_node}, active_window=moved_win)
        assert batch is not None
        assert [a.op for a in batch.actions] == [
            ActionOp.DOUBLE_CLICK,
            ActionOp.TYPE,
            ActionOp.HOTKEY,
            ActionOp.HOTKEY,
        ]
        assert batch.actions[0].id == 77
    finally:
        mem.close()


def test_macro_recorder_refuses_sensitive_windows_and_secret_text() -> None:
    sm = MacroRecorderStateMachine()
    vault = ActiveWindow("1Password Vault", "1password.exe", Rect(0, 0, 900, 700), hwnd=1)
    assert not sm.on_click(x=200, y=200, button="left", active_window=vault, now_s=1.0)
    assert sm.skipped_sensitive == 1

    # Typing an API key pattern into a normal window is scrubbed on flush!
    normal = ActiveWindow("Notes", "notepad.exe", Rect(0, 0, 900, 700), hwnd=2)
    secret = "sk-abcdefghijklmnop"
    for ch in secret:
        vk = 0xBD if ch == "-" else ord(ch.upper())
        sm.on_key(vk_code=vk, is_down=True, active_window=normal)
        sm.on_key(vk_code=vk, is_down=False, active_window=normal)
    _, _, steps = sm.finalize()
    assert steps == []
    assert sm.skipped_sensitive >= 2
