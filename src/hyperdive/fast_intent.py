"""Sub-20ms Local Intent Fast-Path Router (0 LLM calls for deterministic desktop commands).

Intercepts pure, unambiguous single-intent commands (window/tab switching, known app launch,
scroll, media/browser/edit hotkeys, ad skip, high-confidence learned macros) and executes them
directly through HyperDiveMcpServer (preserving Tutor Mode, SafetyPolicy, Confirm Gate, and HUD)
in <20ms instead of paying ~2,400ms of cloud round-trips. Complex/multi-step goals return None
in <0.2ms and fall straight through to Gemini 4 Live / BrainRouter.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import time
from typing import Any

from hyperdive.input_os import _APP_ALIASES


@dataclass(frozen=True, slots=True)
class FastIntentResult:
    """Outcome of a zero-LLM local fast-path execution."""

    handled: bool
    intent: str
    summary: str
    elapsed_ms: float
    tool_name: str = ""
    tool_result: dict[str, Any] | None = None


# Never short-circuit multi-step or generative/search prompts locally!
_COMPOUND_OR_LLM_RE = re.compile(
    r"\b(?:and\s+then|then|and\s+(?:search|open|click|type|write|draw|ask|play|find|watch|scroll|close|generate|go|send|show|make|create|tell|compare|summarize)|"
    r"search\s+for|look\s+up|draw\s+|generate\s+|write\s+|draft\s+|explain\s+|summarize\s+|compare\s+|what\s+is|who\s+is|how\s+do|why\s+|can\s+you\s+tell|"
    r"delete|remove|pay|buy|checkout|purchase|transfer|publish|uninstall|format|shutdown|restart)\b",
    re.IGNORECASE,
)

_FOCUS_RE = re.compile(
    r"^(?:hey\s+hyperdive[,\s]+)?(?:please\s+|can\s+you\s+)?(?:go\s+back\s+to|switch\s+(?:back\s+)?to|back\s+to|return\s+to|focus(?:\s+on)?|bring\s+up)\s+(.+?)[.!?]*$",
    re.IGNORECASE,
)

_CLOSE_OTHER_TABS_RE = re.compile(
    r"^(?:hey\s+hyperdive[,\s]+)?(?:please\s+)?close\s+.*?\btabs?\s+(?:except|other\s+than)\s+(?:for\s+)?(.+?)[.!?]*$",
    re.IGNORECASE,
)

_CLOSE_NAMED_TAB_RE = re.compile(
    r"^(?:hey\s+hyperdive[,\s]+)?(?:please\s+)?close\s+(?:the\s+)?(.+?)\s+tab[.!?]*$",
    re.IGNORECASE,
)

_OPEN_APP_RE = re.compile(
    r"^(?:hey\s+hyperdive[,\s]+)?(?:please\s+|can\s+you\s+)?(?:open|launch|start)\s+(?:the\s+)?(.+?)[.!?]*$",
    re.IGNORECASE,
)

_TRAILING_NOISE_RE = re.compile(
    r"(?:[,\s]+(?:the\s+image\s+(?:you|we|i)\s+generated|the\s+one\s+we\s+had|that\s+(?:you|i)\s+opened|window|tab|app|page|please))+$",
    re.IGNORECASE,
)

_EXACT_HOTKEYS: dict[str, tuple[str, list[str], str]] = {
    "close tab": ("close_tab", ["ctrl", "w"], "Closed tab"),
    "close this tab": ("close_tab", ["ctrl", "w"], "Closed tab"),
    "new tab": ("new_tab", ["ctrl", "t"], "Opened new tab"),
    "open new tab": ("new_tab", ["ctrl", "t"], "Opened new tab"),
    "reopen tab": ("reopen_tab", ["ctrl", "shift", "t"], "Reopened closed tab"),
    "undo close tab": ("reopen_tab", ["ctrl", "shift", "t"], "Reopened closed tab"),
    "next tab": ("next_tab", ["ctrl", "tab"], "Next tab"),
    "previous tab": ("prev_tab", ["ctrl", "shift", "tab"], "Previous tab"),
    "prev tab": ("prev_tab", ["ctrl", "shift", "tab"], "Previous tab"),
    "refresh": ("refresh", ["f5"], "Refreshed page"),
    "refresh page": ("refresh", ["f5"], "Refreshed page"),
    "reload": ("refresh", ["f5"], "Reloaded page"),
    "reload page": ("refresh", ["f5"], "Reloaded page"),
    "go back": ("nav_back", ["alt", "left"], "Went back"),
    "back": ("nav_back", ["alt", "left"], "Went back"),
    "go forward": ("nav_forward", ["alt", "right"], "Went forward"),
    "forward": ("nav_forward", ["alt", "right"], "Went forward"),
    "undo": ("undo", ["ctrl", "z"], "Undid last action"),
    "redo": ("redo", ["ctrl", "y"], "Redid action"),
    "copy": ("copy", ["ctrl", "c"], "Copied selection"),
    "copy that": ("copy", ["ctrl", "c"], "Copied selection"),
    "paste": ("paste", ["ctrl", "v"], "Pasted clipboard"),
    "paste it": ("paste", ["ctrl", "v"], "Pasted clipboard"),
    "select all": ("select_all", ["ctrl", "a"], "Selected all"),
    "pause": ("play_pause", ["space"], "Toggled play/pause"),
    "play": ("play_pause", ["space"], "Toggled play/pause"),
    "resume": ("play_pause", ["space"], "Toggled play/pause"),
    "pause video": ("play_pause", ["space"], "Toggled play/pause"),
    "play video": ("play_pause", ["space"], "Toggled play/pause"),
    "fullscreen": ("fullscreen", ["f11"], "Toggled fullscreen"),
    "full screen": ("fullscreen", ["f11"], "Toggled fullscreen"),
    "exit fullscreen": ("fullscreen", ["escape"], "Exited fullscreen"),
    "escape": ("escape", ["escape"], "Pressed Escape"),
    "page down": ("page_down", ["pagedown"], "Page down"),
    "page up": ("page_up", ["pageup"], "Page up"),
    "minimize": ("minimize", ["win", "down"], "Minimized window"),
    "minimize window": ("minimize", ["win", "down"], "Minimized window"),
    "maximize": ("maximize", ["win", "up"], "Maximized window"),
    "maximize window": ("maximize", ["win", "up"], "Maximized window"),
    "volume up": ("volume_up", ["volume_up"], "Volume up"),
    "turn up volume": ("volume_up", ["volume_up"], "Volume up"),
    "turn up the volume": ("volume_up", ["volume_up"], "Volume up"),
    "louder": ("volume_up", ["volume_up"], "Volume up"),
    "volume down": ("volume_down", ["volume_down"], "Volume down"),
    "turn down volume": ("volume_down", ["volume_down"], "Volume down"),
    "turn down the volume": ("volume_down", ["volume_down"], "Volume down"),
    "quieter": ("volume_down", ["volume_down"], "Volume down"),
    "mute": ("volume_mute", ["volume_mute"], "Toggled mute"),
    "unmute": ("volume_mute", ["volume_mute"], "Toggled mute"),
    "next song": ("media_next", ["media_next"], "Next track"),
    "next track": ("media_next", ["media_next"], "Next track"),
    "previous song": ("media_prev", ["media_prev"], "Previous track"),
    "previous track": ("media_prev", ["media_prev"], "Previous track"),
    "scroll to top": ("scroll_top", ["ctrl", "home"], "Scrolled to top"),
    "top of page": ("scroll_top", ["ctrl", "home"], "Scrolled to top"),
    "scroll to bottom": ("scroll_bottom", ["ctrl", "end"], "Scrolled to bottom"),
    "bottom of page": ("scroll_bottom", ["ctrl", "end"], "Scrolled to bottom"),
    "zoom in": ("zoom_in", ["ctrl", "plus"], "Zoomed in"),
    "zoom out": ("zoom_out", ["ctrl", "minus"], "Zoomed out"),
    "reset zoom": ("zoom_reset", ["ctrl", "0"], "Reset zoom"),
}

_SCROLL_COMMANDS: dict[str, tuple[str, int, str]] = {
    "scroll down": ("down", 6, "Scrolled down"),
    "scroll down a bit": ("down", 3, "Scrolled down"),
    "scroll down more": ("down", 10, "Scrolled down further"),
    "scroll down fast": ("down", 14, "Scrolled down fast"),
    "scroll up": ("up", 6, "Scrolled up"),
    "scroll up a bit": ("up", 3, "Scrolled up"),
    "scroll up more": ("up", 10, "Scrolled up further"),
    "scroll up fast": ("up", 14, "Scrolled up fast"),
    "scroll left": ("left", 6, "Scrolled left"),
    "scroll right": ("right", 6, "Scrolled right"),
}


def _clean_phrase(text: str) -> str:
    s = re.sub(r"\s+", " ", text.strip())
    s = re.sub(r"^(?:hey\s+hyperdive[,\s]+|please\s+)", "", s, flags=re.IGNORECASE)
    return s.rstrip(".!?").strip()


def _notify_hud(tool_srv: Any, text: str) -> None:
    perc = getattr(tool_srv, "perception", None)
    hud = getattr(perc, "hud", None)
    if hud is not None:
        try:
            hud.set_boxes([], banner=f"HyperDive ⚡ {text[:100]}")
        except Exception:
            pass


def try_fast_intent(text: str, tool_srv: Any) -> FastIntentResult | None:
    """Attempt to execute a pure deterministic command locally in <20ms (0 LLM round-trips).

    Returns None immediately (<0.2ms) for any multi-step, ambiguous, or novel request so the
    LLM / Live Omni session handles it normally.
    """
    t0 = time.perf_counter()
    raw = text.strip()
    if not raw or len(raw) > 120:
        return None

    # Allow trailing clarifying phrases like "go back to chatgpt, the image you generated"
    # before checking compound/LLM guard!
    m_focus = _FOCUS_RE.match(raw)
    if m_focus is not None:
        target = _TRAILING_NOISE_RE.sub("", m_focus.group(1)).strip(" ,")
        if target and not re.search(r"\b(?:and|then)\b", target, re.IGNORECASE):
            # 1. Try instant Browser CDP tab switch first (matches URL + title across all windows!).
            cdp = getattr(tool_srv, "cdp", None)
            if cdp is not None and cdp.available():
                cdp_res = tool_srv.call_tool("browser_action", {"action": "switch_tab", "query": target})
                if cdp_res.get("switched") or cdp_res.get("tutor_mode"):
                    label = (
                        f"Switched tab → {(cdp_res.get('tab') or cdp_res.get('matched_tab') or {}).get('title', target)}"
                    )
                    _notify_hud(tool_srv, label)
                    return FastIntentResult(
                        handled=True,
                        intent="focus_tab_cdp",
                        summary=label,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        tool_name="browser_action",
                        tool_result=cdp_res,
                    )
            # 2. Fallback to Win32 focus_window (live windows + minimized + _window_memory + UIA tab!).
            foc_res = tool_srv.call_tool("focus_window", {"query": target})
            if foc_res.get("focused") or foc_res.get("tutor_mode"):
                win_title = (foc_res.get("window") or foc_res.get("matched_window") or {}).get("title", target)
                tab = foc_res.get("switched_tab") or ""
                label = f"Back on {tab or win_title}"
                _notify_hud(tool_srv, label)
                return FastIntentResult(
                    handled=True,
                    intent="focus_window",
                    summary=label,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    tool_name="focus_window",
                    tool_result=foc_res,
                )
            # Not currently open — let Gemini 4 Live decide whether to open it or ask!
            return None

    m_close_except = _CLOSE_OTHER_TABS_RE.match(raw)
    if m_close_except is not None:
        keep_target = _TRAILING_NOISE_RE.sub("", m_close_except.group(1)).strip(" ,")
        if keep_target:
            cl_res = tool_srv.call_tool("browser_action", {"action": "close_tabs", "keep": keep_target})
            if cl_res.get("blocking_dialog"):
                dlg = cl_res["blocking_dialog"]
                btns = ", ".join(dlg.get("buttons") or [])
                label = f"Blocked by dialog ({btns or dlg.get('window_title', 'confirm')}) — {len(cl_res.get('still_open') or [])} tab(s) still open"
                _notify_hud(tool_srv, label)
                return FastIntentResult(
                    handled=True,
                    intent="close_other_tabs_blocked",
                    summary=label,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    tool_name="browser_action",
                    tool_result=cl_res,
                )
            if (cl_res.get("completed") and cl_res.get("closed", 0) > 0) or cl_res.get("tutor_mode"):
                label = f"Closed {cl_res.get('closed', 0)} tab(s), kept {keep_target}"
                _notify_hud(tool_srv, label)
                return FastIntentResult(
                    handled=True,
                    intent="close_other_tabs",
                    summary=label,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    tool_name="browser_action",
                    tool_result=cl_res,
                )
            return None

    m_close_named = _CLOSE_NAMED_TAB_RE.match(raw)
    if m_close_named is not None:
        tab_q = _TRAILING_NOISE_RE.sub("", m_close_named.group(1)).strip(" ,")
        if tab_q and tab_q.lower() not in ("this", "current", "the", "active"):
            cl_res = tool_srv.call_tool("browser_action", {"action": "close_tabs", "query": tab_q})
            if cl_res.get("blocking_dialog"):
                dlg = cl_res["blocking_dialog"]
                btns = ", ".join(dlg.get("buttons") or [])
                label = f"Blocked by dialog ({btns or dlg.get('window_title', 'confirm')}) — '{tab_q}' still open"
                _notify_hud(tool_srv, label)
                return FastIntentResult(
                    handled=True,
                    intent="close_named_tab_blocked",
                    summary=label,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    tool_name="browser_action",
                    tool_result=cl_res,
                )
            if (cl_res.get("completed") and cl_res.get("closed", 0) > 0) or cl_res.get("tutor_mode"):
                label = f"Closed '{tab_q}' tab"
                _notify_hud(tool_srv, label)
                return FastIntentResult(
                    handled=True,
                    intent="close_named_tab",
                    summary=label,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    tool_name="browser_action",
                    tool_result=cl_res,
                )
            return None

    if _COMPOUND_OR_LLM_RE.search(raw):
        return None

    clean_low = _clean_phrase(raw).lower()

    # 3. Exact instant hotkeys (close tab, pause/play, undo, copy, paste, refresh, back, etc.).
    if clean_low in _EXACT_HOTKEYS:
        intent_name, keys, label = _EXACT_HOTKEYS[clean_low]
        res = tool_srv.call_tool(
            "act_batch",
            {
                "epoch": tool_srv.perception.clock.current,
                "speech": label,
                "actions": [{"op": "hotkey", "keys": keys}],
            },
        )
        _notify_hud(tool_srv, label)
        return FastIntentResult(
            handled=True,
            intent=intent_name,
            summary=label,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            tool_name="act_batch",
            tool_result=res,
        )

    # 4. Instant scroll reflexes.
    if clean_low in _SCROLL_COMMANDS:
        direction, amount, label = _SCROLL_COMMANDS[clean_low]
        res = tool_srv.call_tool(
            "act_batch",
            {
                "epoch": tool_srv.perception.clock.current,
                "speech": label,
                "actions": [{"op": "scroll", "direction": direction, "amount": amount}],
            },
        )
        _notify_hud(tool_srv, label)
        return FastIntentResult(
            handled=True,
            intent="scroll",
            summary=label,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            tool_name="act_batch",
            tool_result=res,
        )

    # 5. Instant Skip Ad / Dismiss modal reflex.
    if clean_low in ("skip ad", "skip the ad", "skip", "dismiss popup", "close popup"):
        res = tool_srv.call_tool("watch_reflex", {"duration_s": 0.35, "max_triggers": 1})
        if res.get("triggered"):
            label = f"Skipped via local reflex ({res['triggered']} action)"
            _notify_hud(tool_srv, label)
            return FastIntentResult(
                handled=True,
                intent="watch_reflex",
                summary=label,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                tool_name="watch_reflex",
                tool_result=res,
            )
        return None

    # 6. Known single-app launch (automatically focuses existing window first via anti-duplicate open_app!).
    m_open = _OPEN_APP_RE.match(raw)
    if m_open is not None:
        app_candidate = _TRAILING_NOISE_RE.sub("", m_open.group(1)).strip(" ,").lower()
        if app_candidate in _APP_ALIASES or (
            app_candidate.endswith(".exe") and " " not in app_candidate
        ):
            res = tool_srv.call_tool(
                "act_batch",
                {
                    "epoch": tool_srv.perception.clock.current,
                    "speech": f"Open {app_candidate}",
                    "actions": [{"op": "open_app", "app": app_candidate}],
                },
            )
            reused = bool(res.get("reused_existing_window"))
            label = f"Focused {app_candidate}" if reused else f"Opened {app_candidate}"
            _notify_hud(tool_srv, label)
            return FastIntentResult(
                handled=True,
                intent="open_app",
                summary=label,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                tool_name="act_batch",
                tool_result=res,
            )

    # 7. High-confidence local Procedural Skill Memory replay (zero LLM calls on saved macros!).
    mem = getattr(tool_srv, "memory", None)
    if mem is not None:
        try:
            active_win = tool_srv._get_active_window()
            hits = mem.search_skills(clean_low, exe=active_win.exe, limit=1)
            if hits:
                top = hits[0]
                if top.goal.strip().lower() == clean_low and top.confidence >= 0.7:
                    rep = tool_srv.call_tool("replay_memory", {"skill_id": top.skill_id})
                    if rep.get("replayed"):
                        label = f"Replayed skill '{top.goal}'"
                        _notify_hud(tool_srv, label)
                        return FastIntentResult(
                            handled=True,
                            intent="replay_memory",
                            summary=label,
                            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                            tool_name="replay_memory",
                            tool_result=rep,
                        )
        except Exception:
            pass

    return None
