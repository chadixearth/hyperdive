"""Tests for HyperDive Procedural Skill & App-Landmark Memory."""

from __future__ import annotations

from pathlib import Path
import json
import subprocess
import time

from hyperdive.memory import GorusBridge, ProceduralMemory, RecordedStep
from hyperdive.protocol import ActionOp, ActionStep, ActiveWindow, Rect, UiNode


def test_memory_learns_matches_and_rebinds_across_changed_uia_ids(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    mem = ProceduralMemory(db, enable_gorus=False)
    try:
        win1 = ActiveWindow("Settings — Chrome", "chrome.exe", Rect(100, 50, 1200, 800), hwnd=1)
        node1 = UiNode(14, "Button", "Save changes", Rect(900, 650, 120, 36), src="uia", stable_key="btn-save")

        rec = RecordedStep.from_action_step(
            ActionStep(op=ActionOp.CLICK, id=14, button="left"),
            node=node1,
            active_window=win1,
        )
        assert rec is not None
        skill = mem.remember_skill(goal="Save settings in Chrome", exe="chrome.exe", steps=[rec], elapsed_ms=12.0)
        assert skill is not None
        assert skill.success_count == 1

        # Next run: window moved and UIA gave the Save button a totally different numeric ID (99)!
        win2 = ActiveWindow("Settings — Chrome", "chrome.exe", Rect(0, 0, 1920, 1040), hwnd=2)
        node2 = UiNode(99, "Button", "Save changes", Rect(1400, 820, 120, 36), src="uia", stable_key="btn-save")

        t0 = time.perf_counter()
        matched = mem.match_for_replay("save my settings in chrome", active_window=win2)
        lookup_ms = (time.perf_counter() - t0) * 1000.0
        assert matched is not None
        assert matched.skill_id == skill.skill_id
        assert lookup_ms < 15.0

        batch = mem.build_replay_batch(matched, epoch=7, node_map={99: node2}, active_window=win2)
        assert batch is not None
        assert batch.epoch == 7
        assert batch.actions[0].op == ActionOp.CLICK
        assert batch.actions[0].id == 99
        assert batch.preconditions.exe == "chrome.exe"
        assert batch.preconditions.require_hashes[99] == node2.signature()

        # If the element disappeared (drift), build_replay_batch refuses to guess and returns None!
        assert mem.build_replay_batch(matched, epoch=7, node_map={}, active_window=win2) is None
    finally:
        mem.close()


def test_memory_visual_relative_coordinates_scale_when_window_moves() -> None:
    mem = ProceduralMemory(":memory:")
    try:
        win_a = ActiveWindow("Miscrits", "miscrits.exe", Rect(400, 100, 1000, 600), hwnd=1)
        # Click exactly at center of window (900, 400) -> rel=(0.5, 0.5)
        rec = RecordedStep.from_action_step(
            ActionStep(op=ActionOp.CLICK, x=900, y=400),
            node=None,
            active_window=win_a,
        )
        assert rec is not None
        assert rec.target_src == "visual"
        skill = mem.remember_skill(goal="Click Miscrits bush", exe="miscrits.exe", steps=[rec])
        assert skill is not None

        # Window moved to (100, 200) and resized to 800x400 -> center is now (500, 400)!
        win_b = ActiveWindow("Miscrits", "miscrits.exe", Rect(100, 200, 800, 400), hwnd=2)
        matched = mem.match_for_replay("Click Miscrits bush", active_window=win_b)
        assert matched is not None
        batch = mem.build_replay_batch(matched, epoch=3, node_map={}, active_window=win_b)
        assert batch is not None
        assert batch.actions[0].x == 500
        assert batch.actions[0].y == 400

        # App anchor also resolves live coordinates relative to moved window.
        anc = mem.remember_anchor(
            exe="miscrits.exe",
            label="Sunfall Wildflower",
            role="VisualTarget",
            rel_x=0.5,
            rel_y=0.5,
            src="visual",
        )
        assert anc is not None
        assert anc.resolve_point(win_b) == (500, 400)
        found = mem.search_anchors("wildflower", exe="miscrits.exe")
        assert len(found) == 1
        assert found[0].to_dict(active_window=win_b)["live_xy"] == [500, 400]
    finally:
        mem.close()


def test_memory_refuses_secrets_sensitive_nodes_and_decays_failing_skills() -> None:
    mem = ProceduralMemory(":memory:")
    try:
        win = ActiveWindow("Login — Chrome", "chrome.exe", Rect(0, 0, 1920, 1080), hwnd=1)
        pw_node = UiNode(5, "Edit", "Password", Rect(400, 300, 200, 32), sensitive=True)

        # Sensitive UIA node must never be cached.
        assert RecordedStep.from_action_step(ActionStep(op=ActionOp.TYPE, id=5, text="hello"), node=pw_node, active_window=win) is None

        # Secret text patterns must never be cached.
        normal_node = UiNode(6, "Edit", "Notes", Rect(400, 300, 200, 32), sensitive=False)
        assert (
            RecordedStep.from_action_step(
                ActionStep(op=ActionOp.TYPE, id=6, text="sk-secret-key-1234567890abcdef"),
                node=normal_node,
                active_window=win,
            )
            is None
        )

        # Password manager windows must never be cached.
        vault_win = ActiveWindow("1Password Vault", "1password.exe", Rect(0, 0, 1000, 700), hwnd=2)
        assert RecordedStep.from_action_step(ActionStep(op=ActionOp.CLICK, id=6), node=normal_node, active_window=vault_win) is None

        # Failing skills decay below 0.6 success rate and stop auto-replaying.
        ok_step = RecordedStep(op="hotkey", keys=("ctrl", "s"))
        sk = mem.remember_skill(goal="Quick save doc", exe="notepad.exe", steps=[ok_step])
        assert sk is not None
        np_win = ActiveWindow("Untitled - Notepad", "notepad.exe", Rect(0, 0, 1000, 700), hwnd=3)
        assert mem.match_for_replay("Quick save doc", active_window=np_win) is not None

        mem.record_outcome(sk.skill_id, success=False)
        mem.record_outcome(sk.skill_id, success=False)
        # 1 success / 3 total = 0.33 < 0.6 -> automatically stops auto-replaying!
        assert mem.match_for_replay("Quick save doc", active_window=np_win) is None
    finally:
        mem.close()


def test_gorus_bridge_parses_real_json_schema_and_mirrors_skills() -> None:
    calls: list[list[str]] = []

    def fake_runner(cmd, **_kwargs):
        calls.append(list(cmd))
        if "search" in cmd:
            payload = [
                {
                    "memory": {"id": "abc123", "kind": "pattern", "text": "Use Edge for YouTube playback", "tags": ["hyperdive"]},
                    "score": 0.82,
                },
                {
                    "memory": {"id": "low999", "kind": "note", "text": "Irrelevant note"},
                    "score": 0.12,
                },
            ]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="added", stderr="")

    bridge = GorusBridge(binary="gorus", namespace="hyperdive", runner=fake_runner)
    mem = ProceduralMemory(":memory:", gorus=bridge)
    try:
        assert mem.stats()["gorus_enabled"] is True
        hints = mem.format_hints("open youtube in edge", exe="msedge.exe")
        assert len(hints["gorus_notes"]) == 1
        assert hints["gorus_notes"][0]["text"] == "Use Edge for YouTube playback"

        sk = mem.remember_skill(goal="Open Edge", exe="", steps=[RecordedStep(op="open_app", app="msedge.exe")])
        assert sk is not None
        assert bridge.mirror_skill(sk, async_write=False) is True
        assert any(c[1] == "add" and "-ns" in c and "hyperdive" in c for c in calls)
    finally:
        mem.close()
