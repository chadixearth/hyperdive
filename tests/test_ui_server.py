"""Tests for HyperDive Companion UI HTTP server, security headers, CSRF/Host guards, and .env key hygiene."""

from __future__ import annotations

import json
from pathlib import Path
import re

import httpx

from hyperdive.ui_server import (
    CSP_HEADER,
    HyperDiveUiController,
    HyperDiveUiServer,
    STATIC_DIR,
    UiRuntimeConfig,
)


def _start_test_server(tmp_path: Path) -> tuple[HyperDiveUiServer, HyperDiveUiController]:
    ctrl = HyperDiveUiController(
        UiRuntimeConfig(
            repo_dir=tmp_path,
            enable_hud=False,
            enable_killswitch=False,
            lazy_perception=True,
        )
    )
    srv = HyperDiveUiServer(ctrl, host="127.0.0.1", port=0)
    srv.start_background()
    return srv, ctrl


def test_ui_security_headers_host_check_csrf_and_key_hygiene(tmp_path: Path) -> None:
    srv, ctrl = _start_test_server(tmp_path)
    base = f"http://127.0.0.1:{srv.port}"
    try:
        with httpx.Client(base_url=base, timeout=5.0) as client:
            # 1. GET / returns HTML with strict security headers and JSON boot token.
            r_home = client.get("/")
            assert r_home.status_code == 200
            assert r_home.headers["content-security-policy"] == CSP_HEADER
            assert "'unsafe-inline'" not in r_home.headers["content-security-policy"]
            assert r_home.headers["x-content-type-options"] == "nosniff"
            assert r_home.headers["x-frame-options"] == "DENY"
            assert r_home.headers["referrer-policy"] == "no-referrer"
            assert "camera=()" in r_home.headers["permissions-policy"]

            m = re.search(r'<script id="hd-boot" type="application/json">(.*?)</script>', r_home.text)
            assert m is not None
            token = json.loads(m.group(1))["csrfToken"]
            assert token == srv.csrf_token

            # 2. DNS rebinding Host-header guard rejects foreign Host headers.
            r_bad_host = client.get("/api/state", headers={"Host": f"evil.example:{srv.port}"})
            assert r_bad_host.status_code == 403

            # 3. POST without CSRF token or with wrong Origin is rejected (403).
            assert client.post("/api/mode", json={"mode": "control"}).status_code == 403
            assert (
                client.post(
                    "/api/mode",
                    json={"mode": "control"},
                    headers={"X-HyperDive-Token": "wrong-token"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/mode",
                    json={"mode": "control"},
                    headers={"X-HyperDive-Token": token, "Origin": "http://evil.example"},
                ).status_code
                == 403
            )

            # 4. Valid CSRF token toggles Control mode, Chat/Voice input mode, and MCP handshake.
            r_mode = client.post(
                "/api/mode",
                json={"mode": "control"},
                headers={"X-HyperDive-Token": token},
            )
            assert r_mode.status_code == 200
            assert r_mode.json()["control_mode"] == "control"

            r_in = client.post(
                "/api/input-mode",
                json={"input_mode": "voice"},
                headers={"X-HyperDive-Token": token},
            )
            assert r_in.status_code == 200
            assert r_in.json()["input_mode"] == "voice"

            r_in_chat = client.post(
                "/api/input-mode",
                json={"input_mode": "chat"},
                headers={"X-HyperDive-Token": token},
            )
            assert r_in_chat.status_code == 200
            assert r_in_chat.json()["input_mode"] == "chat"

            r_mcp = client.post("/api/mcp/test", json={}, headers={"X-HyperDive-Token": token})
            assert r_mcp.status_code == 200
            assert r_mcp.json()["ok"] is True
            assert "get_screen_delta" in r_mcp.json()["tools"]

            # Procedural memory API endpoints (GET + CSRF-protected clear).
            r_mem = client.get("/api/memory")
            assert r_mem.status_code == 200
            assert "stats" in r_mem.json()
            assert client.post("/api/memory/delete", json={"clear_all": True}).status_code == 403
            r_mem_clr = client.post(
                "/api/memory/delete",
                json={"clear_all": True},
                headers={"X-HyperDive-Token": token},
            )
            assert r_mem_clr.status_code == 200
            assert r_mem_clr.json()["cleared"] is True

            # Macro Recorder, Spotlight, Reflex Guard & Live Voice endpoints enforce CSRF protection.
            assert client.post("/api/record/start", json={}).status_code == 403
            assert client.post("/api/spotlight", json={}).status_code == 403
            assert client.post("/api/reflex", json={"enabled": True}).status_code == 403
            assert client.post("/api/voice/start", json={}).status_code == 403
            assert client.post("/api/voice/stop", json={}).status_code == 403
            r_vstop = client.post(
                "/api/voice/stop",
                json={},
                headers={"X-HyperDive-Token": token},
            )
            assert r_vstop.status_code == 200
            assert r_vstop.json()["active"] is False
            r_rfx = client.post(
                "/api/reflex",
                json={"enabled": True, "skip_ads": True, "dismiss_modals": True},
                headers={"X-HyperDive-Token": token},
            )
            assert r_rfx.status_code == 200
            assert r_rfx.json()["skip_ads"] is True

            # Real-time SSE push stream (/api/events) delivers immediate state event with strict CSP.
            with client.stream("GET", "/api/events") as r_sse:
                assert r_sse.status_code == 200
                assert "text/event-stream" in r_sse.headers["content-type"]
                assert r_sse.headers["content-security-policy"] == CSP_HEADER
                lines = []
                for line in r_sse.iter_lines():
                    lines.append(line)
                    if line.startswith("data:"):
                        break
                assert any(l == "event: state" for l in lines)
                assert any(l.startswith("data:") and '"control_mode"' in l for l in lines)

            # 5. Saving an API key writes to .env (stripping newlines) and NEVER leaks value in /api/state.
            secret = "sk-never-leak-this-987654321"
            r_save = client.post(
                "/api/keys",
                json={"key": "DEEPSEEK_API_KEY", "value": f"{secret}\nINJECTED=1"},
                headers={"X-HyperDive-Token": token},
            )
            assert r_save.status_code == 200
            assert secret not in r_save.text

            env_text = (tmp_path / ".env").read_text(encoding="utf-8")
            assert f"DEEPSEEK_API_KEY={secret}INJECTED=1" in env_text
            assert "\nINJECTED=1" not in env_text  # newline injection stripped

            # Unknown env keys are rejected.
            r_bad_key = client.post(
                "/api/keys",
                json={"key": "PATH", "value": "C:\\evil"},
                headers={"X-HyperDive-Token": token},
            )
            assert r_bad_key.status_code == 400

            # /api/state contains no secret value and safely carries any user-supplied XSS string as JSON text.
            r_state = client.get("/api/state")
            assert r_state.status_code == 200
            assert secret not in r_state.text
            assert "antigravity" in r_state.json()["mcp_snippets"]
            assert "voice_live" in r_state.json()
            assert "devices" in r_state.json()["voice_live"]

            # 6. Static JS/CSS served cleanly and contain zero innerHTML/eval XSS sinks.
            r_js = client.get("/app.js")
            assert r_js.status_code == 200
            assert ".innerHTML" not in r_js.text
            assert "insertAdjacentHTML" not in r_js.text
            assert "document.write" not in r_js.text
            assert "eval(" not in r_js.text
            assert (STATIC_DIR / "styles.css").is_file()
    finally:
        srv.close()
        ctrl.close()
