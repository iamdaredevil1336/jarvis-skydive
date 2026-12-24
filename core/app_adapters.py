"""
core/app_adapters.py — Application-Specific Semantic Automation Adapters.

Provides semantic automation adapters so JARVIS understands how applications
work (DOM / UIA / IPC) rather than relying blindly on raw coordinates.

Stage d includes ChromeAdapter (Normal Chrome CDP via chrome://inspect/#remote-debugging)
and YouTubeAdapter (search, suggestions, organic result selection, verified <video> playback).
Stage f expands this registry with Explorer, VS Code, Settings, Notepad, Word, and Task Manager.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable
from urllib.parse import quote_plus

from core import action_logger, outcome


class ChromeAdapter:
    """Attach and control the user's NORMAL Chrome over CDP (no separate browser)."""

    name = "chrome"

    def __init__(self, session_getter: Callable[[], Any] | None = None) -> None:
        self._session_getter = session_getter

    @staticmethod
    def cdp_status() -> dict[str, Any]:
        from actions.browser_control import _registry, discover_chrome_cdp

        diag = discover_chrome_cdp()
        sess = _registry.get_existing("chrome")
        diag["attached"] = bool(sess is not None and getattr(sess, "_attached_cdp", False))
        diag["endpoint"] = getattr(sess, "_cdp_endpoint", "") if sess is not None else ""
        return diag

    def get_session(self) -> tuple[Any | None, str | None]:
        if self._session_getter is not None:
            try:
                sess = self._session_getter()
                return sess, None
            except Exception as exc:
                return None, str(exc)

        from actions.browser_control import _registry, discover_chrome_cdp

        diag = discover_chrome_cdp()
        if not diag.get("ok") and not _registry.has("chrome"):
            return None, str(diag.get("diagnostic") or "Normal Chrome CDP is not reachable.")
        try:
            sess = _registry.get("chrome")
            return sess, None
        except Exception as exc:
            return None, str(exc)

    def open_url(self, url: str) -> dict[str, Any]:
        sess, err = self.get_session()
        if sess is None:
            return {"ok": False, "error": err or "Chrome CDP unavailable."}
        try:
            res = sess.run(sess.go_to(url))
            return {"ok": f"status={outcome.DONE}" in str(res), "detail": str(res)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def list_tabs(self) -> dict[str, Any]:
        sess, err = self.get_session()
        if sess is None:
            return {"ok": False, "error": err or "Chrome CDP unavailable.", "tabs": []}
        try:
            res = sess.run(sess.list_tabs())
            # Strip <<<UNTRUSTED>>> wrapper if present to parse JSON cleanly
            raw = str(res)
            start = raw.find("[")
            end = raw.rfind("]")
            tabs = json.loads(raw[start:end + 1]) if start >= 0 and end >= start else []
            return {"ok": True, "tabs": tabs, "raw": raw}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "tabs": []}

    def switch_tab(self, target: Any) -> dict[str, Any]:
        sess, err = self.get_session()
        if sess is None:
            return {"ok": False, "error": err or "Chrome CDP unavailable."}
        try:
            res = sess.run(sess.switch_tab(target))
            return {"ok": f"status={outcome.DONE}" in str(res), "detail": str(res)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


class YouTubeAdapter:
    """Semantic YouTube DOM automation over Normal Chrome CDP."""

    name = "youtube"

    def __init__(self, chrome: ChromeAdapter | None = None) -> None:
        self.chrome = chrome or ChromeAdapter()

    def search_and_play(self, query: str, *, index: int = 1, timeout_s: float = 35.0) -> dict[str, Any]:
        """Open/focus YouTube, search `query` in search bar, click video #`index`, verify playback."""
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "error": "YouTube search query is empty."}
        sess, err = self.chrome.get_session()
        if sess is None:
            return {"ok": False, "cdp_required": True, "error": err or "Normal Chrome CDP is not attached."}

        async def _flow() -> dict[str, Any]:
            trace: list[str] = []
            await sess._launch()
            assert sess._context is not None

            # 1) Prefer an existing YouTube tab or adopt active Chrome tab cleanly
            page = await sess._get_page()
            for p in sess._context.pages:
                if sess._is_usable_page(p) and "youtube.com" in (p.url or "").lower():
                    page = p
                    sess._page = p
                    try:
                        await p.bring_to_front()
                    except Exception:
                        pass
                    break

            cur_url = (page.url or "").lower()
            if "youtube.com" not in cur_url:
                await page.goto("https://www.youtube.com/", wait_until="domcontentloaded", timeout=20_000)
                await asyncio.sleep(0.5)
            trace.append(f"opened:{page.url}")

            # 2) Dismiss cookie/consent modal if blocking YouTube UI
            consent_js = """() => {
                const btns = [...document.querySelectorAll('button, tp-yt-paper-button')];
                for (const b of btns) {
                    const txt = (b.innerText || b.getAttribute('aria-label') || '').trim().toLowerCase();
                    if (txt === 'accept all' || txt === 'reject all' || txt === 'i agree') {
                        b.click();
                        return txt;
                    }
                }
                return '';
            }"""
            try:
                dismissed = await page.evaluate(consent_js)
                if dismissed:
                    trace.append(f"dismissed_consent:{dismissed}")
                    await asyncio.sleep(0.4)
            except Exception:
                pass

            # 3) Wait for and click the real YouTube search box cleanly
            search_loc = page.locator(
                'input[name="search_query"], ytd-searchbox input, #search-input input'
            ).first
            await search_loc.wait_for(state="visible", timeout=12_000)
            await search_loc.scroll_into_view_if_needed()
            await search_loc.click(timeout=5_000)
            await search_loc.fill("")
            await search_loc.type(q, delay=20)
            trace.append(f"typed_search:{q}")

            # Submit via Search button (or Enter fallback)
            clicked_btn = False
            for btn_sel in (
                'button.ytSearchboxComponentSearchButton',
                '#search-icon-legacy',
                'button[aria-label="Search"]',
            ):
                try:
                    btn = page.locator(btn_sel).first
                    if await btn.is_visible():
                        await btn.click(timeout=3_000)
                        clicked_btn = True
                        break
                except Exception:
                    continue
            if not clicked_btn:
                await search_loc.press("Enter")
            trace.append("submitted_search")

            # 4) Wait for /results DOM & organic video cards
            await page.wait_for_function(
                """() => {
                    const onResults = location.pathname.includes('/results') || location.search.includes('search_query=');
                    const vids = document.querySelectorAll('ytd-video-renderer a#video-title');
                    return onResults && vids.length > 0;
                }""",
                timeout=15_000,
            )
            await asyncio.sleep(0.5)

            extract_js = """() => {
                const cards = [...document.querySelectorAll('ytd-video-renderer')];
                const items = [];
                for (const c of cards) {
                    if (c.closest('ytd-ad-slot-renderer, ytd-in-feed-ad-layout-renderer')) continue;
                    const a = c.querySelector('a#video-title');
                    if (!a || !a.href) continue;
                    if (!a.href.includes('/watch')) continue;
                    const r = a.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) continue;
                    const ch = c.querySelector('ytd-channel-name #text, ytd-channel-name a');
                    const title = (a.getAttribute('title') || a.innerText || '').trim();
                    if (!title) continue;
                    items.push({
                        index: items.length + 1,
                        title,
                        channel: ch ? (ch.innerText || '').trim() : '',
                        href: a.href,
                        rect: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
                    });
                }
                return items;
            }"""
            results = await page.evaluate(extract_js)
            if not results:
                return {"ok": False, "error": f"No organic video results found on YouTube for {q!r}.", "trace": trace}

            pick_idx = max(1, min(int(index), len(results))) - 1
            chosen = results[pick_idx]
            trace.append(f"picked_result:#{pick_idx + 1}:{chosen['title'][:60]}")

            # 5) Click the selected organic video title link and confirm /watch load
            chosen_href = chosen["href"]
            vid_part = chosen_href.split("v=")[-1].split("&")[0] if "v=" in chosen_href else chosen_href
            clicked_vid = False
            try:
                loc = page.locator(f'ytd-video-renderer a#video-title[href*="{vid_part}"]').first
                await loc.scroll_into_view_if_needed()
                await loc.click(timeout=6_000)
                clicked_vid = True
            except Exception:
                # DOM JS click fallback on exact card link
                await page.evaluate(
                    """(vid) => {
                        const a = [...document.querySelectorAll('ytd-video-renderer a#video-title')].find(x => x.href && x.href.includes(vid));
                        if (a) a.click();
                    }""",
                    vid_part,
                )
                clicked_vid = True
            trace.append(f"clicked_video:{clicked_vid}")

            await page.wait_for_function(
                "() => location.pathname === '/watch' && !!document.querySelector('video')",
                timeout=15_000,
            )

            # 6) Dismiss skip-ad if shown and verify actual <video> playback
            await asyncio.sleep(0.8)
            try:
                skip = page.locator('.ytp-skip-ad-button, .ytp-ad-skip-button-modern').first
                if await skip.is_visible():
                    await skip.click(timeout=1_500)
                    trace.append("skipped_ad")
                    await asyncio.sleep(0.4)
            except Exception:
                pass

            play_state_js = """async () => {
                const v = document.querySelector('video');
                if (!v) return {hasVideo: false};
                if (v.paused) {
                    const btn = document.querySelector('button.ytp-play-button');
                    if (btn) btn.click();
                    try { await v.play(); } catch (e) {}
                }
                await new Promise(r => setTimeout(r, 650));
                const h1 = document.querySelector('h1.ytd-watch-metadata yt-formatted-string, h1.ytd-video-primary-info-renderer');
                const ch = document.querySelector('#owner #channel-name #text, ytd-channel-name #text');
                return {
                    hasVideo: true,
                    url: location.href,
                    pageTitle: document.title,
                    videoTitle: h1 ? (h1.innerText || '').trim() : chosenTitleFallback(),
                    channel: ch ? (ch.innerText || '').trim() : '',
                    paused: Boolean(v.paused),
                    readyState: Number(v.readyState || 0),
                    currentTime: Number((v.currentTime || 0).toFixed(2)),
                    duration: Number((v.duration || 0).toFixed(2)),
                };
                function chosenTitleFallback() {
                    return (document.title || '').replace(/ - YouTube$/i, '').trim();
                }
            }"""
            state = await page.evaluate(play_state_js)
            # Second check if time advanced or unpaused cleanly
            if state.get("hasVideo") and state.get("paused"):
                try:
                    await page.keyboard.press("k")
                    await asyncio.sleep(0.5)
                    state = await page.evaluate(play_state_js)
                except Exception:
                    pass

            playing = bool(
                state.get("hasVideo")
                and (not state.get("paused", True) or float(state.get("currentTime") or 0.0) > 0.0)
                and int(state.get("readyState") or 0) >= 1
            )
            trace.append(f"verified_playing:{playing}")
            try:
                action_logger.log_action(
                    "youtube_search_and_play",
                    origin="cdp_dom",
                    target=f"{q} -> {state.get('videoTitle') or chosen['title']}",
                    ok=playing,
                    verified=playing,
                    detail=f"url={state.get('url')} t={state.get('currentTime')}s",
                    capture_screenshot=False,
                )
            except Exception:
                pass
            return {
                "ok": playing,
                "verified": playing,
                "query": q,
                "url": state.get("url") or page.url,
                "title": state.get("videoTitle") or chosen["title"],
                "channel": state.get("channel") or chosen.get("channel", ""),
                "paused": state.get("paused"),
                "current_time": state.get("currentTime", 0.0),
                "ready_state": state.get("readyState", 0),
                "results_count": len(results),
                "trace": trace,
                "error": "" if playing else f"Opened watch page ({state.get('url')}) but <video> did not confirm active playback.",
            }

        try:
            return sess.run(_flow(), timeout=max(20, int(timeout_s)))
        except Exception as exc:
            return {"ok": False, "error": f"YouTube CDP flow failed: {exc}"}

    def search_results(self, query: str, *, max_results: int = 6) -> dict[str, Any]:
        """Search YouTube via Normal Chrome CDP and return visible non-ad results."""
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "error": "Query is empty.", "results": []}
        sess, err = self.chrome.get_session()
        if sess is None:
            return {"ok": False, "cdp_required": True, "error": err or "Chrome CDP unavailable.", "results": []}

        async def _flow() -> dict[str, Any]:
            page = await sess._get_page()
            target_url = f"https://www.youtube.com/results?search_query={quote_plus(q)}"
            await page.goto(target_url, wait_until="domcontentloaded", timeout=20_000)
            await page.wait_for_function(
                "() => document.querySelectorAll('ytd-video-renderer a#video-title').length > 0",
                timeout=12_000,
            )
            items = await page.evaluate(
                """(limit) => {
                    const out = [];
                    for (const c of document.querySelectorAll('ytd-video-renderer')) {
                        if (c.closest('ytd-ad-slot-renderer')) continue;
                        const a = c.querySelector('a#video-title');
                        if (!a || !a.href) continue;
                        const ch = c.querySelector('ytd-channel-name #text');
                        const dur = c.querySelector('ytd-thumbnail-overlay-time-status-renderer');
                        out.push({
                            title: (a.getAttribute('title') || a.innerText || '').trim(),
                            channel: ch ? (ch.innerText || '').trim() : '',
                            duration: dur ? (dur.innerText || '').trim() : '',
                            url: a.href,
                        });
                        if (out.length >= limit) break;
                    }
                    return out;
                }""",
                max(1, min(15, int(max_results))),
            )
            return {"ok": bool(items), "url": page.url, "results": items or []}

        try:
            return sess.run(_flow(), timeout=30)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "results": []}

    def player_command(self, cmd: str, *, value: float = 0.0) -> dict[str, Any]:
        """Control the active YouTube player over Chrome CDP (`play_pause`, `seek`, `next`, `mute`, `section`)."""
        sess, err = self.chrome.get_session()
        if sess is None:
            return {"ok": False, "cdp_required": True, "error": err or "Chrome CDP unavailable."}
        c = str(cmd or "").strip().lower()

        async def _flow() -> dict[str, Any]:
            page = await sess._get_page()
            if c == "play_pause":
                res = await page.evaluate(
                    """() => {
                        const v = document.querySelector('video');
                        if (!v) return {ok: false, error: 'No video element on active tab.'};
                        if (v.paused) v.play(); else v.pause();
                        return {ok: true, paused: Boolean(v.paused), currentTime: Number((v.currentTime||0).toFixed(2))};
                    }"""
                )
                return res
            if c == "seek":
                res = await page.evaluate(
                    """(delta) => {
                        const v = document.querySelector('video');
                        if (!v) return {ok: false, error: 'No video element on active tab.'};
                        v.currentTime = Math.max(0, Number(v.currentTime || 0) + Number(delta || 0));
                        return {ok: true, currentTime: Number(v.currentTime.toFixed(2))};
                    }""",
                    float(value),
                )
                return res
            if c == "next":
                btn = page.locator("a.ytp-next-button").first
                if await btn.count() > 0:
                    await btn.click(timeout=3_000)
                    await asyncio.sleep(0.6)
                    return {"ok": True, "url": page.url}
                return {"ok": False, "error": "Next video button not found."}
            if c == "mute":
                res = await page.evaluate(
                    """() => {
                        const v = document.querySelector('video');
                        if (!v) return {ok: false, error: 'No video element on active tab.'};
                        v.muted = !v.muted;
                        return {ok: true, muted: Boolean(v.muted)};
                    }"""
                )
                return res
            if c == "section":
                sec = str(value or "home").strip().lower()
                urls = {
                    "home": "https://www.youtube.com/",
                    "shorts": "https://www.youtube.com/shorts",
                    "subscriptions": "https://www.youtube.com/feed/subscriptions",
                    "history": "https://www.youtube.com/feed/history",
                }
                u = urls.get(sec)
                if not u:
                    return {"ok": False, "error": f"Unknown YouTube section: {sec}"}
                await page.goto(u, wait_until="domcontentloaded", timeout=15_000)
                return {"ok": True, "url": page.url}
            return {"ok": False, "error": f"Unsupported YouTube command: {cmd}"}

        try:
            return sess.run(_flow(), timeout=20)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


_CHROME = ChromeAdapter()
_YOUTUBE = YouTubeAdapter(_CHROME)


def get_adapter(name_or_app: str) -> Any:
    key = str(name_or_app or "").strip().lower()
    if "youtube" in key or "yt" == key:
        return _YOUTUBE
    if "chrome" in key:
        return _CHROME
    return None
