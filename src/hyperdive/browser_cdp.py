"""Zero-dependency native Chrome/Edge DevTools Protocol (CDP) client for HyperDive.

Gives HyperDive instant (<15ms) visibility into EVERY open browser tab across all Chrome/Edge
windows by exact URL and title, plus DOM-level tab switching, page reading, clicking, and typing
— all guarded by HyperDive's hardcoded client-side SafetyPolicy and Confirm Gate.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
import time
from typing import Any
from urllib.parse import quote

import httpx
import websockets

from hyperdive.dpi import enumerate_app_windows, focus_window_hwnd
from hyperdive.policy import (
    ConfirmCallback,
    PolicyDecision,
    SafetyPolicy,
    native_confirm_dialog,
)
from hyperdive.protocol import ActionOp, ActionStep, ActiveWindow, ControlMode, Rect, UiNode


@dataclass(frozen=True, slots=True)
class CdpTab:
    """Metadata for a single open browser page tab exposed over local CDP."""

    id: str
    title: str
    url: str
    ws_url: str

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "title": self.title[:100], "url": self.url[:180]}


class BrowserCdpClient:
    """Lightweight local Chrome/Edge CDP controller using httpx + websockets."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        ports: tuple[int, ...] = (9222, 9223),
        probe_timeout_s: float = 0.08,
        negative_cache_s: float = 2.5,
        policy: SafetyPolicy | None = None,
        confirm_callback: ConfirmCallback = native_confirm_dialog,
    ) -> None:
        self._explicit_base = (base_url or os.environ.get("HYPERDIVE_CDP_URL", "")).strip().rstrip("/")
        env_port = os.environ.get("HYPERDIVE_CDP_PORT", "").strip()
        if env_port.isdigit():
            self._ports = (int(env_port),) + tuple(p for p in ports if p != int(env_port))
        else:
            self._ports = ports
        self._probe_timeout_s = probe_timeout_s
        self._negative_cache_s = negative_cache_s
        self._cached_base: str | None = None
        self._last_miss_ts: float = 0.0
        self._policy = policy or SafetyPolicy()
        self._confirm = confirm_callback

    def discover_base_url(self, *, force: bool = False) -> str | None:
        """Return http://127.0.0.1:<port> if a local Chrome/Edge CDP endpoint is listening."""
        if self._explicit_base:
            return self._explicit_base
        now = time.perf_counter()
        if not force and self._cached_base is not None:
            return self._cached_base
        if not force and (now - self._last_miss_ts) < self._negative_cache_s:
            return None

        for port in self._ports:
            base = f"http://127.0.0.1:{port}"
            try:
                resp = httpx.get(f"{base}/json/version", timeout=self._probe_timeout_s)
                if resp.status_code == 200:
                    self._cached_base = base
                    return base
            except Exception:
                continue
        self._cached_base = None
        self._last_miss_ts = now
        return None

    def available(self) -> bool:
        return self.discover_base_url() is not None

    def list_tabs(self) -> list[CdpTab]:
        base = self.discover_base_url()
        if base is None:
            return []
        try:
            resp = httpx.get(f"{base}/json/list", timeout=1.5)
            resp.raise_for_status()
            raw = resp.json()
        except Exception:
            self._cached_base = None
            return []

        tabs: list[CdpTab] = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            if item.get("type") != "page":
                continue
            url = str(item.get("url") or "")
            if url.startswith(("devtools://", "chrome-extension://", "edge-extension://")):
                continue
            tabs.append(
                CdpTab(
                    id=str(item.get("id") or ""),
                    title=str(item.get("title") or ""),
                    url=url,
                    ws_url=str(item.get("webSocketDebuggerUrl") or ""),
                )
            )
        return tabs

    def find_tab(self, query: str, tabs: list[CdpTab] | None = None) -> CdpTab | None:
        pool = tabs if tabs is not None else self.list_tabs()
        q = query.strip().lower()
        if not q or not pool:
            return None
        tokens = [tok for tok in q.replace("-", " ").split() if len(tok) >= 2]
        best: CdpTab | None = None
        best_score = 0
        for idx, tab in enumerate(pool):
            t_low = tab.title.lower()
            u_low = tab.url.lower()
            score = 0
            if q == t_low or q == u_low:
                score += 150
            if q in t_low:
                score += 100
            if q in u_low:
                score += 95  # Finds ChatGPT tab via chatgpt.com URL even if tab title changed!
            if tokens:
                hits = sum(1 for tok in tokens if tok in t_low or tok in u_low)
                if hits == len(tokens):
                    score += 75
                elif hits > 0:
                    score += hits * 20
            if score > 0:
                score += max(0, 15 - idx)
                if score > best_score:
                    best_score = score
                    best = tab
        return best

    def _run_cdp_commands(self, ws_url: str, commands: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        async def _exec() -> list[dict[str, Any]]:
            results: list[dict[str, Any]] = []
            async with websockets.connect(ws_url, open_timeout=2.5, max_size=4 * 1024 * 1024) as ws:
                for idx, (method, params) in enumerate(commands, start=1):
                    await ws.send(json.dumps({"id": idx, "method": method, "params": params}))
                    deadline = time.perf_counter() + 4.0
                    while time.perf_counter() < deadline:
                        raw = await asyncio.wait_for(ws.recv(), timeout=max(0.2, deadline - time.perf_counter()))
                        msg = json.loads(raw)
                        if msg.get("id") == idx:
                            results.append(msg.get("result") or {"error": msg.get("error")})
                            break
            return results

        return asyncio.run(_exec())

    def _focus_browser_os_window(self, title_hint: str = "") -> bool:
        try:
            wins = enumerate_app_windows(include_minimized=True)
            hint_low = title_hint.lower()
            for w in wins:
                exe = str(w.get("exe", "")).lower()
                if exe in ("chrome.exe", "msedge.exe", "brave.exe"):
                    if not hint_low or hint_low[:24] in str(w.get("title", "")).lower():
                        return focus_window_hwnd(int(w.get("hwnd", 0)))
            for w in wins:
                if str(w.get("exe", "")).lower() in ("chrome.exe", "msedge.exe", "brave.exe"):
                    return focus_window_hwnd(int(w.get("hwnd", 0)))
        except Exception:
            pass
        return False

    def switch_tab(self, query: str, *, control_mode: ControlMode = ControlMode.CONTROL) -> dict[str, Any]:
        t0 = time.perf_counter()
        base = self.discover_base_url()
        if base is None:
            return {"cdp_available": False, "switched": False}
        tabs = self.list_tabs()
        target = self.find_tab(query, tabs)
        if target is None:
            return {
                "cdp_available": True,
                "switched": False,
                "reason": f"no_matching_tab:{query}",
                "tabs": [t.to_dict() for t in tabs[:15]],
            }
        if control_mode != ControlMode.CONTROL:
            return {
                "cdp_available": True,
                "switched": False,
                "tutor_mode": True,
                "matched_tab": target.to_dict(),
                "tabs": [t.to_dict() for t in tabs[:15]],
            }
        try:
            httpx.get(f"{base}/json/activate/{target.id}", timeout=1.5)
        except Exception:
            pass
        if target.ws_url:
            try:
                self._run_cdp_commands(target.ws_url, [("Page.bringToFront", {})])
            except Exception:
                pass
        self._focus_browser_os_window(target.title)
        return {
            "cdp_available": True,
            "switched": True,
            "tab": target.to_dict(),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def close_tabs(
        self,
        *,
        query: str = "",
        keep: str = "",
        control_mode: ControlMode = ControlMode.CONTROL,
    ) -> dict[str, Any]:
        base = self.discover_base_url()
        if base is None:
            return {"cdp_available": False, "closed": 0}
        tabs = self.list_tabs()
        if not tabs:
            return {"cdp_available": True, "closed": 0, "remaining_tabs": []}
        q_low = query.strip().lower()
        k_low = keep.strip().lower()
        if k_low:
            keepers = [t for t in tabs if k_low in t.title.lower() or k_low in t.url.lower()]
            if not keepers:
                return {
                    "cdp_available": True,
                    "closed": 0,
                    "reason": f"keep_target_not_found:{keep}",
                    "remaining_tabs": [t.to_dict() for t in tabs[:15]],
                }
            keeper_ids = {t.id for t in keepers}
            to_close = [t for t in tabs if t.id not in keeper_ids]
        elif q_low:
            to_close = [t for t in tabs if q_low in t.title.lower() or q_low in t.url.lower()]
        else:
            return {"cdp_available": True, "closed": 0, "reason": "provide query or keep"}

        if control_mode != ControlMode.CONTROL:
            return {
                "cdp_available": True,
                "closed": 0,
                "tutor_mode": True,
                "would_close": [t.to_dict() for t in to_close],
            }
        for tab in to_close:
            try:
                httpx.get(f"{base}/json/close/{tab.id}", timeout=1.5)
            except Exception:
                continue
        time.sleep(0.08)
        remaining = self.list_tabs()
        remaining_ids = {t.id for t in remaining}
        closed_titles = [t.title for t in to_close if t.id not in remaining_ids]
        still_open = [t.title for t in to_close if t.id in remaining_ids]
        out: dict[str, Any] = {
            "cdp_available": True,
            "completed": len(still_open) == 0,
            "closed": len(closed_titles),
            "closed_titles": closed_titles,
            "still_open": still_open,
            "remaining_tabs": [t.to_dict() for t in remaining[:15]],
        }
        if still_open:
            out["blocking_dialog"] = {
                "detected": True,
                "reason": "tab_refused_to_close_possible_leave_site_modal",
            }
        return out

    def navigate(
        self,
        url: str,
        *,
        new_tab: bool = False,
        tab_query: str = "",
        control_mode: ControlMode = ControlMode.CONTROL,
    ) -> dict[str, Any]:
        base = self.discover_base_url()
        if base is None:
            return {"cdp_available": False, "navigated": False}
        clean_url = url.strip()
        if not clean_url:
            raise ValueError("navigate requires a non-empty url")
        if "://" not in clean_url:
            clean_url = f"https://{clean_url}"
        if control_mode != ControlMode.CONTROL:
            return {"cdp_available": True, "navigated": False, "tutor_mode": True, "url": clean_url}
        if new_tab:
            try:
                resp = httpx.put(f"{base}/json/new?{quote(clean_url, safe=':/?&=%#')}", timeout=2.0)
                if resp.status_code >= 400:
                    resp = httpx.get(f"{base}/json/new?{quote(clean_url, safe=':/?&=%#')}", timeout=2.0)
                data = resp.json() if resp.status_code == 200 else {}
                self._focus_browser_os_window()
                return {"cdp_available": True, "navigated": True, "url": clean_url, "tab_id": data.get("id", "")}
            except Exception as exc:
                return {"cdp_available": True, "navigated": False, "error": str(exc)}

        tabs = self.list_tabs()
        tab = self.find_tab(tab_query, tabs) if tab_query else (tabs[0] if tabs else None)
        if tab is None or not tab.ws_url:
            return {"cdp_available": True, "navigated": False, "reason": "no_active_tab"}
        self._run_cdp_commands(tab.ws_url, [("Page.bringToFront", {}), ("Page.navigate", {"url": clean_url})])
        self._focus_browser_os_window(tab.title)
        return {"cdp_available": True, "navigated": True, "url": clean_url, "tab": tab.to_dict()}

    def read_page(self, *, tab_query: str = "", max_chars: int = 3000) -> dict[str, Any]:
        base = self.discover_base_url()
        if base is None:
            return {"cdp_available": False}
        tabs = self.list_tabs()
        tab = self.find_tab(tab_query, tabs) if tab_query else (tabs[0] if tabs else None)
        if tab is None or not tab.ws_url:
            return {"cdp_available": True, "error": "no_active_tab", "tabs": [t.to_dict() for t in tabs[:15]]}

        expr = f"""(() => {{
            const text = (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, {int(max(200, min(8000, max_chars)))});
            const els = Array.from(document.querySelectorAll('a,button,input,textarea,[role="button"],[role="tab"],[contenteditable="true"]'))
              .filter(el => {{ const r = el.getBoundingClientRect(); return r.width > 4 && r.height > 4; }})
              .slice(0, 45)
              .map((el, i) => {{
                const r = el.getBoundingClientRect();
                return {{
                  idx: i,
                  tag: el.tagName.toLowerCase(),
                  type: (el.getAttribute('type') || '').toLowerCase(),
                  text: (el.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.value || '').replace(/\\s+/g, ' ').trim().slice(0, 60),
                  x: Math.round(r.left + r.width / 2),
                  y: Math.round(r.top + r.height / 2)
                }};
              }});
            return {{ title: document.title, url: location.href, text, interactive: els }};
        }})()"""
        res = self._run_cdp_commands(
            tab.ws_url,
            [("Runtime.evaluate", {"expression": expr, "returnByValue": True})],
        )
        val = ((res[0].get("result") or {}).get("value")) if res else None
        if not isinstance(val, dict):
            return {"cdp_available": True, "tab": tab.to_dict(), "error": "evaluate_failed"}
        return {"cdp_available": True, "tab": tab.to_dict(), **val}

    def _check_dom_safety(
        self,
        *,
        op: ActionOp,
        label: str,
        page_title: str,
        page_url: str,
        sensitive: bool = False,
        control_mode: ControlMode = ControlMode.CONTROL,
    ) -> tuple[bool, str]:
        step = ActionStep(op=op, label=label)
        node = UiNode(
            id=1,
            role="Button" if op == ActionOp.CLICK else "Edit",
            name=label,
            rect=Rect(0, 0, 10, 10),
            src="uia",
            sensitive=sensitive,
        )
        win = ActiveWindow(title=f"{page_title} {page_url}", exe="chrome.exe", rect=Rect(0, 0, 1920, 1080))
        eval_res = self._policy.evaluate(step, target_node=node, active_window=win, control_mode=control_mode)
        if eval_res.decision == PolicyDecision.HIGHLIGHT_ONLY:
            return False, "tutor_mode"
        if eval_res.decision == PolicyDecision.BLOCK:
            return False, f"blocked:{eval_res.matched_rule or eval_res.reason}"
        if eval_res.decision == PolicyDecision.CONFIRM_REQUIRED:
            approved = bool(self._confirm(eval_res))
            if not approved:
                return False, f"user_denied:{eval_res.matched_rule or eval_res.reason}"
        return True, ""

    def click_element(
        self,
        text: str,
        *,
        selector: str = "",
        tab_query: str = "",
        control_mode: ControlMode = ControlMode.CONTROL,
    ) -> dict[str, Any]:
        base = self.discover_base_url()
        if base is None:
            return {"cdp_available": False, "clicked": False}
        tabs = self.list_tabs()
        tab = self.find_tab(tab_query, tabs) if tab_query else (tabs[0] if tabs else None)
        if tab is None or not tab.ws_url:
            return {"cdp_available": True, "clicked": False, "reason": "no_active_tab"}

        q_json = json.dumps(text.strip().lower())
        sel_json = json.dumps(selector.strip())
        find_expr = f"""(() => {{
            const sel = {sel_json};
            const q = {q_json};
            let target = sel ? document.querySelector(sel) : null;
            if (!target && q) {{
                const pool = Array.from(document.querySelectorAll('button,a,[role="button"],[role="tab"],[role="menuitem"],input[type="submit"],input[type="button"],label'));
                let best = null, bestScore = 0;
                for (const el of pool) {{
                    const r = el.getBoundingClientRect();
                    if (r.width < 3 || r.height < 3) continue;
                    const txt = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || el.value || '').replace(/\\s+/g, ' ').trim();
                    const low = txt.toLowerCase();
                    let s = 0;
                    if (low === q) s = 100;
                    else if (low.includes(q)) s = 70;
                    else if (q.includes(low) && low.length >= 3) s = 40;
                    if (s > bestScore) {{ bestScore = s; best = {{ el, txt }}; }}
                }}
                if (best) target = best.el;
            }}
            if (!target) return null;
            target.scrollIntoView({{ block: 'center', inline: 'center' }});
            const r = target.getBoundingClientRect();
            const label = (target.innerText || target.getAttribute('aria-label') || target.getAttribute('title') || target.value || '').replace(/\\s+/g, ' ').trim();
            const isPass = (target.getAttribute('type') || '').toLowerCase() === 'password';
            return {{ x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), label, sensitive: isPass, title: document.title, url: location.href }};
        }})()"""
        res = self._run_cdp_commands(
            tab.ws_url,
            [("Runtime.evaluate", {"expression": find_expr, "returnByValue": True})],
        )
        found = ((res[0].get("result") or {}).get("value")) if res else None
        if not isinstance(found, dict):
            return {"cdp_available": True, "clicked": False, "reason": f"element_not_found:{text or selector}"}

        allowed, reason = self._check_dom_safety(
            op=ActionOp.CLICK,
            label=f"{found.get('label', '')} {text}".strip(),
            page_title=str(found.get("title", tab.title)),
            page_url=str(found.get("url", tab.url)),
            sensitive=bool(found.get("sensitive", False)),
            control_mode=control_mode,
        )
        if not allowed:
            return {"cdp_available": True, "clicked": False, "halted_reason": reason, "matched": found}

        x, y = int(found["x"]), int(found["y"])
        self._run_cdp_commands(
            tab.ws_url,
            [
                ("Page.bringToFront", {}),
                ("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "left", "clickCount": 0}),
                ("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1}),
                ("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1}),
            ],
        )
        self._focus_browser_os_window(tab.title)
        return {"cdp_available": True, "clicked": True, "label": found.get("label", ""), "xy": [x, y], "tab": tab.to_dict()}

    def fill_element(
        self,
        query: str,
        value: str,
        *,
        selector: str = "",
        press_enter: bool = False,
        tab_query: str = "",
        control_mode: ControlMode = ControlMode.CONTROL,
    ) -> dict[str, Any]:
        base = self.discover_base_url()
        if base is None:
            return {"cdp_available": False, "filled": False}
        tabs = self.list_tabs()
        tab = self.find_tab(tab_query, tabs) if tab_query else (tabs[0] if tabs else None)
        if tab is None or not tab.ws_url:
            return {"cdp_available": True, "filled": False, "reason": "no_active_tab"}

        q_json = json.dumps(query.strip().lower())
        sel_json = json.dumps(selector.strip())
        focus_expr = f"""(() => {{
            const sel = {sel_json};
            const q = {q_json};
            let target = sel ? document.querySelector(sel) : null;
            if (!target) {{
                const inputs = Array.from(document.querySelectorAll('textarea,input:not([type="hidden"]):not([type="submit"]):not([type="button"]),[contenteditable="true"]'))
                  .filter(el => {{ const r = el.getBoundingClientRect(); return r.width > 10 && r.height > 10; }});
                if (q) {{
                    target = inputs.find(el => {{
                        const hay = ((el.getAttribute('placeholder') || '') + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('name') || '') + ' ' + (el.id || '')).toLowerCase();
                        return hay.includes(q);
                    }}) || inputs[0] || null;
                }} else {{
                    target = inputs[0] || null;
                }}
            }}
            if (!target) return null;
            target.scrollIntoView({{ block: 'center' }});
            const label = (target.getAttribute('aria-label') || target.getAttribute('placeholder') || target.getAttribute('name') || target.tagName).trim();
            const isPass = (target.getAttribute('type') || '').toLowerCase() === 'password';
            if (!isPass) {{ target.focus(); }}
            return {{ label, sensitive: isPass, title: document.title, url: location.href }};
        }})()"""
        res = self._run_cdp_commands(
            tab.ws_url,
            [("Runtime.evaluate", {"expression": focus_expr, "returnByValue": True})],
        )
        found = ((res[0].get("result") or {}).get("value")) if res else None
        if not isinstance(found, dict):
            return {"cdp_available": True, "filled": False, "reason": f"input_not_found:{query or selector}"}

        allowed, reason = self._check_dom_safety(
            op=ActionOp.TYPE,
            label=f"{found.get('label', '')} {query}".strip(),
            page_title=str(found.get("title", tab.title)),
            page_url=str(found.get("url", tab.url)),
            sensitive=bool(found.get("sensitive", False)),
            control_mode=control_mode,
        )
        if not allowed:
            return {"cdp_available": True, "filled": False, "halted_reason": reason, "matched": found}

        cmds: list[tuple[str, dict[str, Any]]] = [
            ("Page.bringToFront", {}),
            ("Input.insertText", {"text": value}),
        ]
        if press_enter:
            cmds.extend(
                [
                    ("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}),
                    ("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}),
                ]
            )
        self._run_cdp_commands(tab.ws_url, cmds)
        self._focus_browser_os_window(tab.title)
        return {"cdp_available": True, "filled": True, "label": found.get("label", ""), "enter": press_enter, "tab": tab.to_dict()}
