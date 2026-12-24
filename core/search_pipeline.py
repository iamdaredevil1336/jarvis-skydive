"""Structured search pipeline for web, YouTube, and cross-site lookup.

Centralizes query normalization, engine URL construction, structured result
parsing (`SearchItem` / `SearchResponse`), and staged backend fallbacks so
`actions/web_search.py`, `actions/youtube_video.py`, and `core/skydive_instant.py`
share one consistent, testable search process.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
import json
import os
import platform
import re
import shutil
import subprocess
import time
from typing import Callable
from urllib.parse import parse_qs, quote_plus, unquote, urlparse
import webbrowser

SITE_URLS: dict[str, str] = {
    "google": "https://www.google.com",
    "youtube": "https://www.youtube.com",
    "yt": "https://www.youtube.com",
    "you tube": "https://www.youtube.com",
    "github": "https://github.com",
    "wikipedia": "https://www.wikipedia.org",
    "wiki": "https://www.wikipedia.org",
    "reddit": "https://www.reddit.com",
    "gmail": "https://mail.google.com",
    "chatgpt": "https://chatgpt.com",
    "stackoverflow": "https://stackoverflow.com",
    "amazon": "https://www.amazon.com",
    "netflix": "https://www.netflix.com",
    "bing": "https://www.bing.com",
    "duckduckgo": "https://duckduckgo.com",
}

SEARCH_SITE_ALIASES: dict[str, str] = {
    "yt": "youtube",
    "you tube": "youtube",
    "youtube": "youtube",
    "google": "google",
    "github": "github",
    "wikipedia": "wikipedia",
    "wiki": "wikipedia",
    "reddit": "reddit",
    "amazon": "amazon",
    "bing": "bing",
    "duckduckgo": "duckduckgo",
    "ddg": "duckduckgo",
}

SEARCH_URL_TEMPLATES: dict[str, str] = {
    "google": "https://www.google.com/search?q={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "github": "https://github.com/search?q={q}",
    "wikipedia": "https://en.wikipedia.org/w/index.php?search={q}",
    "reddit": "https://www.reddit.com/search/?q={q}",
    "amazon": "https://www.amazon.com/s?k={q}",
    "bing": "https://www.bing.com/search?q={q}",
    "duckduckgo": "https://duckduckgo.com/?q={q}",
}

_YT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
_YT_COOKIES = {
    "CONSENT": "YES+cb.20210328-17-p0.en+FX+667",
    "SOCS": "CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiA_LyaBg",
}
_YT_VIDEO_FILTER = "EgIQAQ%3D%3D"

_LEAD_NOISE_RE = re.compile(
    r"^(?:hey\s+jarvis[,:\s]+|jarvis[,:\s]+|please\s+|can\s+you\s+|could\s+you\s+)",
    re.I,
)
_ENGINE_PAT = r"(?:yt|you\s*tube|youtube|google|github|wikipedia|wiki|reddit|amazon|bing|duckduckgo|ddg)"


@dataclass
class SearchItem:
    """One normalized search result across web, news, or YouTube."""

    title: str
    url: str = ""
    snippet: str = ""
    source: str = ""
    duration: str = ""
    views: str = ""
    video_id: str = ""


@dataclass
class SearchResponse:
    """Structured output returned by `search_web` and `search_youtube`."""

    ok: bool
    engine: str
    query: str
    mode: str = "search"
    items: list[SearchItem] = field(default_factory=list)
    summary: str = ""
    backend: str = ""
    elapsed_ms: float = 0.0
    error: str = ""

    def format_text(self) -> str:
        """Render a clean, uniform text representation."""
        if self.summary and not self.items:
            return self.summary.strip()
        if not self.items:
            return self.error or f"No results found for: {self.query}"
        header = (
            f"YouTube search results for: {self.query}"
            if self.engine == "youtube"
            else (
                f"Latest news: {self.query}"
                if self.mode == "news"
                else f"Search results for: {self.query}"
            )
        )
        lines = [header, ""]
        for idx, it in enumerate(self.items, 1):
            meta_parts = [p for p in (it.source, it.duration, it.views) if p]
            meta = f" ({' · '.join(meta_parts)})" if meta_parts else ""
            lines.append(f"{idx}. {it.title}{meta}")
            if it.snippet:
                lines.append(f"   {it.snippet[:160]}")
            if it.url:
                lines.append(f"   {it.url}")
            lines.append("")
        return "\n".join(lines).strip()


def build_search_url(query: str, site: str = "google") -> str:
    """Build a canonical search URL for `site`."""
    canon = SEARCH_SITE_ALIASES.get(str(site or "google").strip().lower(), str(site or "google").strip().lower())
    tpl = SEARCH_URL_TEMPLATES.get(canon, SEARCH_URL_TEMPLATES["google"])
    return tpl.format(q=quote_plus(str(query or "").strip()))


def find_chrome_executable() -> str | None:
    """Locate Google Chrome executable on Windows, macOS, or Linux cleanly."""
    sys_name = platform.system()
    if sys_name == "Windows":
        found = shutil.which("chrome") or shutil.which("chrome.exe")
        if found and os.path.exists(found):
            return found
        try:
            import winreg
            for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as k:
                        val, _ = winreg.QueryValueEx(k, "")
                        p = str(val or "").strip().strip('"')
                        if p and os.path.exists(p):
                            return p
                except OSError:
                    continue
        except Exception:
            pass
        for cand in (
            os.path.expandvars(r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        ):
            if cand and os.path.exists(cand):
                return cand
        return None

    if sys_name == "Darwin":
        app = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        return app if os.path.exists(app) else shutil.which("google-chrome")

    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        p = shutil.which(name)
        if p:
            return p
    return None


def open_url_in_chrome(url: str) -> bool:
    """Open `url` in the user's NORMAL Google Chrome without opening a separate browser unless Chrome is absent."""
    target = str(url or "").strip()
    if not target:
        return False
    # If Normal Chrome CDP session is already attached, navigate cleanly inside it first.
    try:
        from actions import browser_control as _bc
        if _bc._registry.has("chrome"):
            sess = _bc._registry.get_existing("chrome")
            if sess is not None and getattr(sess, "_attached_cdp", False):
                res = sess.run(sess.go_to(target))
                if "status=done" in str(res):
                    return True
    except Exception:
        pass

    sys_name = platform.system()
    chrome_exe = find_chrome_executable()
    try:
        if chrome_exe:
            if sys_name == "Darwin":
                subprocess.Popen(["open", "-a", "Google Chrome", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                subprocess.Popen([chrome_exe, target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    except Exception:
        pass
    return False


def normalize_search_query(raw: str, default_engine: str = "google") -> tuple[str, str]:
    """Extract `(clean_query, canonical_engine)` from natural phrasing."""
    s = " ".join(str(raw or "").strip().split())
    for _ in range(2):
        s2 = _LEAD_NOISE_RE.sub("", s).strip()
        if s2 == s:
            break
        s = s2
    engine = SEARCH_SITE_ALIASES.get(default_engine.lower(), default_engine.lower())

    m1 = re.fullmatch(rf"(?:search|find|look\s+up)\s+(?:(?:on|in)\s+)?({_ENGINE_PAT})\s+(?:for\s+)?(.+)", s, re.I)
    if m1:
        return m1.group(2).strip().strip('"').strip("'"), SEARCH_SITE_ALIASES.get(m1.group(1).lower(), engine)

    m2 = re.fullmatch(rf"({_ENGINE_PAT})\s+search\s+(?:for\s+)?(.+)", s, re.I)
    if m2:
        return m2.group(2).strip().strip('"').strip("'"), SEARCH_SITE_ALIASES.get(m2.group(1).lower(), engine)

    m3 = re.fullmatch(rf"(?:search|find|look\s+up)\s+(.+?)\s+(?:on|in)\s+({_ENGINE_PAT})", s, re.I)
    if m3:
        return m3.group(1).strip().strip('"').strip("'"), SEARCH_SITE_ALIASES.get(m3.group(2).lower(), engine)

    m4 = re.fullmatch(r"(?:google|search\s+(?:the\s+)?(?:web|internet|online|google)?\s*for|search\s+for|web\s+search(?:\s+for)?|look\s+up)\s+(.+)", s, re.I)
    if m4:
        return m4.group(1).strip().strip('"').strip("'"), engine

    return s.strip().strip('"').strip("'"), engine


class DdgHtmlParser(HTMLParser):
    """Lightweight fallback parser for DuckDuckGo HTML results."""

    def __init__(self):
        super().__init__()
        self.items: list[SearchItem] = []
        self._in_title = False
        self._in_snippet = False
        self._cur_href = ""
        self._cur_title: list[str] = []
        self._cur_snippet: list[str] = []

    @property
    def results(self) -> list[dict[str, str]]:
        return [{"title": it.title, "snippet": it.snippet, "url": it.url} for it in self.items]

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        cls = attr_map.get("class", "")
        if tag == "a" and "result__a" in cls:
            self._in_title = True
            self._cur_href = attr_map.get("href", "")
            self._cur_title = []
        elif tag in ("a", "div", "span") and "result__snippet" in cls:
            self._in_snippet = True
            self._cur_snippet = []

    def handle_endtag(self, tag):
        if tag == "a" and self._in_title:
            self._in_title = False
            title = " ".join("".join(self._cur_title).split())
            href = self._cur_href
            if "uddg=" in href:
                qs = parse_qs(urlparse(href).query)
                href = unquote(qs.get("uddg", [href])[0])
            if title and href:
                self.items.append(SearchItem(title=unescape(title), url=href))
        elif self._in_snippet and tag in ("a", "div", "span"):
            self._in_snippet = False
            if self.items and not self.items[-1].snippet:
                self.items[-1].snippet = unescape(" ".join("".join(self._cur_snippet).split()))

    def handle_data(self, data):
        if self._in_title:
            self._cur_title.append(data)
        elif self._in_snippet:
            self._cur_snippet.append(data)


def ddg_html_search(query: str, max_results: int = 6, *, fetch_fn: Callable[[str], str] | None = None) -> list[SearchItem]:
    """Fetch and parse DuckDuckGo HTML fallback results cleanly."""
    clean_q, _ = normalize_search_query(query)
    if not clean_q:
        return []
    url = f"https://html.duckduckgo.com/html/?q={quote_plus(clean_q)}"
    try:
        if fetch_fn is not None:
            html = fetch_fn(url)
        else:
            import requests
            resp = requests.get(url, headers={"User-Agent": _YT_HEADERS["User-Agent"]}, timeout=10)
            if resp.status_code != 200:
                return []
            html = resp.text
        if not html:
            return []
        parser = DdgHtmlParser()
        parser.feed(html)
        return parser.items[:max_results]
    except Exception as exc:
        print(f"[Search] DDG HTML fallback failed: {exc}")
        return []


def _extract_yt_initial_data(html: str) -> dict | None:
    for marker in ("var ytInitialData = ", 'window["ytInitialData"] = ', "ytInitialData = "):
        idx = html.find(marker)
        if idx == -1:
            continue
        start = html.find("{", idx + len(marker))
        if start == -1:
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(html, start)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


def _iter_yt_renderers(node):
    if isinstance(node, dict):
        vr = node.get("videoRenderer")
        if isinstance(vr, dict) and vr.get("videoId"):
            yield vr
        for v in node.values():
            if isinstance(v, (dict, list)):
                yield from _iter_yt_renderers(v)
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                yield from _iter_yt_renderers(item)


def search_youtube(
    query: str,
    max_results: int = 6,
    *,
    fetch_fn: Callable[[str], str] | None = None,
) -> SearchResponse:
    """Structured YouTube video search returning normalized `SearchResponse`."""
    t0 = time.monotonic()
    clean_q, _ = normalize_search_query(query, default_engine="youtube")
    if not clean_q:
        return SearchResponse(ok=False, engine="youtube", query="", error="Empty YouTube search query.")

    url = f"https://www.youtube.com/results?search_query={quote_plus(clean_q)}&sp={_YT_VIDEO_FILTER}"
    try:
        if fetch_fn is not None:
            html = fetch_fn(url)
        else:
            import requests
            resp = requests.get(url, headers=_YT_HEADERS, cookies=_YT_COOKIES, timeout=10)
            html = resp.text or ""
    except Exception as exc:
        return SearchResponse(
            ok=False,
            engine="youtube",
            query=clean_q,
            backend="requests",
            elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2),
            error=str(exc),
        )

    items: list[SearchItem] = []
    seen: set[str] = set()
    data = _extract_yt_initial_data(html)
    if data is not None:
        for vr in _iter_yt_renderers(data):
            vid = str(vr.get("videoId") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) or vid in seen:
                continue
            nav_url = (
                vr.get("navigationEndpoint", {})
                .get("commandMetadata", {})
                .get("webCommandMetadata", {})
                .get("url", "")
            )
            if "/shorts/" in nav_url:
                continue
            seen.add(vid)
            runs = vr.get("title", {}).get("runs") or []
            title = "".join(str(x.get("text") or "") for x in runs if isinstance(x, dict)).strip()
            title = title or str(vr.get("title", {}).get("simpleText") or "") or vid
            ch_runs = vr.get("ownerText", {}).get("runs") or vr.get("longBylineText", {}).get("runs") or []
            channel = "".join(str(x.get("text") or "") for x in ch_runs if isinstance(x, dict)).strip() or "Unknown"
            duration = str(vr.get("lengthText", {}).get("simpleText") or "").strip()
            views = str(
                vr.get("shortViewCountText", {}).get("simpleText")
                or vr.get("viewCountText", {}).get("simpleText")
                or ""
            ).strip()
            items.append(
                SearchItem(
                    title=title,
                    url=f"https://www.youtube.com/watch?v={vid}",
                    source=channel,
                    duration=duration,
                    views=views,
                    video_id=vid,
                )
            )
            if len(items) >= max_results:
                break

    if not items and html:
        for vid in re.findall(r'"videoId":"([A-Za-z0-9_-]{11})"', html):
            if vid in seen or f"/shorts/{vid}" in html:
                continue
            seen.add(vid)
            items.append(
                SearchItem(
                    title=f"Video {vid}",
                    url=f"https://www.youtube.com/watch?v={vid}",
                    source="YouTube",
                    video_id=vid,
                )
            )
            if len(items) >= max_results:
                break

    return SearchResponse(
        ok=bool(items),
        engine="youtube",
        query=clean_q,
        mode="search",
        items=items,
        backend="ytInitialData" if data is not None else "regex",
        elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2),
        error="" if items else f"No YouTube videos found for: {clean_q}",
    )


def search_web(
    query: str,
    *,
    mode: str = "search",
    max_results: int = 6,
    gemini_fn: Callable[[str], str] | None = None,
    ddgs_fn: Callable[[str, int], list[dict]] | None = None,
    html_fn: Callable[[str, int], list[SearchItem]] | None = None,
) -> SearchResponse:
    """Staged web search pipeline: Gemini grounding -> ddgs -> DuckDuckGo HTML."""
    t0 = time.monotonic()
    clean_q, engine = normalize_search_query(query, default_engine="google")
    if not clean_q:
        return SearchResponse(ok=False, engine=engine, query="", mode=mode, error="Empty web search query.")

    if gemini_fn is not None and mode in ("search", "research", "price"):
        try:
            ans = str(gemini_fn(clean_q) or "").strip()
            if ans:
                return SearchResponse(
                    ok=True,
                    engine=engine,
                    query=clean_q,
                    mode=mode,
                    summary=ans,
                    backend="gemini_grounding",
                    elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2),
                )
        except Exception:
            pass

    raw_items: list[SearchItem] = []
    backend = ""
    if ddgs_fn is not None:
        try:
            rows = ddgs_fn(clean_q, max_results) or []
            for r in rows[:max_results]:
                raw_items.append(
                    SearchItem(
                        title=str(r.get("title") or ""),
                        url=str(r.get("url") or r.get("href") or ""),
                        snippet=str(r.get("snippet") or r.get("body") or ""),
                        source=str(r.get("source") or ""),
                    )
                )
            if raw_items:
                backend = "ddgs"
        except Exception:
            raw_items = []

    if not raw_items:
        raw_items = (html_fn(clean_q, max_results) if html_fn is not None else ddg_html_search(clean_q, max_results=max_results)) or []
        if raw_items:
            backend = "ddg_html"

    return SearchResponse(
        ok=bool(raw_items),
        engine=engine,
        query=clean_q,
        mode=mode,
        items=raw_items,
        backend=backend or "none",
        elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2),
        error="" if raw_items else f"No results found for: {clean_q}",
    )
