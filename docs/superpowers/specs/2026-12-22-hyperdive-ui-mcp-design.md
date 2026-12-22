# HyperDive Companion UI & MCP Server Design Spec
**Date:** 2026-12-22  
**Workspace:** `c:\Users\richa\OneDrive\Desktop\DeepDive`

---

## 1. Goals
1. **Friendly Desktop Companion UI (`hyperdive ui`):** Launch a clean, editorial-minimalist floating desktop window (Edge `--app` mode or browser tab backed by an authenticated `127.0.0.1` Python HTTP server) with:
   - Goal input bar, provider & Fast/Slow tier picker, Run / Stop (`2x Esc`) controls
   - 1-click Tutor (Read-Only) <-> Control Mode toggle synced with physical `Ctrl+Shift+A`
   - Live Server-Sent Events (`/api/events`) status & turn feed
   - Masked API key settings drawer (writes to git-ignored `.env`, never returns key values to client JS)
   - Copy-ready **MCP Subscription Connector** snippets for Antigravity, Claude Code, Codex CLI, and Gemini CLI
2. **ToS-Clean MCP Stdio Server (`hyperdive mcp`):** Standard JSON-RPC 2.0 MCP server over `stdin`/`stdout` exposing `get_screen_delta`, `highlight`, `act_batch`, `wait_for_change`, `get_status`, and `clear_hud` so any official subscribed coding harness drives HyperDive safely without OAuth scraping or token proxying.

## 2. UI Design Constraints (`minimalist-ui`)
- Warm monochrome palette (`#F7F6F3` canvas, `#FFFFFF` cards, `1px solid #EAEAEA` borders, `#111111`/`#2F3437` ink, `#787774` muted labels) + muted pastel badges (`#EDF3EC`/`#346538`, `#FBF3DB`/`#956400`, `#FDEBEC`/`#9F2F2D`, `#E1F3FE`/`#1F6C9F`).
- Crisp `6px–10px` radii, flat bento grid, solid `#111111` CTA, physical `<kbd>` shortcut tags, zero emojis, zero gradients, zero heavy shadows, no Inter/Roboto/Open Sans.

## 3. Security Constraints (`frontend-security` + `secrets-hygiene`)
- Bind strictly to `127.0.0.1` only.
- Enforce `Host` header allow-list (`127.0.0.1:<port>`, `localhost:<port>`) to block DNS rebinding.
- Require per-session cryptographic `X-HyperDive-Token` header on all `POST` endpoints.
- Strict CSP (`default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`) with zero `'unsafe-inline'`, plus `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy`.
- Render all dynamic data via `textContent` / DOM nodes only — zero `.innerHTML` XSS sinks.
- Never return `.env` key values in any API response or DOM attribute.
