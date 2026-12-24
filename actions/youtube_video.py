#youtube_video.py
import json
import os
import re
import sys
import time
import subprocess
import shutil
from pathlib import Path
from datetime import datetime
from urllib.parse import quote_plus

from core.search_pipeline import open_url_in_chrome, search_youtube as _search_youtube

try:
    import pyautogui
    _PYAUTOGUI = True
except ImportError:
    _PYAUTOGUI = False

try:
    import numpy as np
    _NUMPY = True
except ImportError:
    _NUMPY = False

try:
    import requests
    _REQUESTS_OK = True
except ImportError:
    _REQUESTS_OK = False

try:
    from youtube_transcript_api import YouTubeTranscriptApi
    _TRANSCRIPT_OK = True
except ImportError:
    _TRANSCRIPT_OK = False

from config import get_os, is_windows, is_mac, is_linux


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR        = _get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

_YT_VIDEO_FILTER = "EgIQAQ%3D%3D"


def _get_api_key() -> str:
    with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["gemini_api_key"]


def _open_url(url: str) -> None:
    try:
        if open_url_in_chrome(url):
            return
    except Exception as e:
        print(f"[YouTube] ⚠️ open_url failed: {e}")


from core.search_pipeline import search_youtube as _search_youtube


def _scrape_videos(query: str, max_results: int = 6) -> list[dict]:
    """Search YouTube via core.search_pipeline and return metadata dicts."""
    if not _REQUESTS_OK or not str(query or "").strip():
        return []
    import requests as _req

    def _fetch(url: str) -> str:
        return _req.get(url, headers=HEADERS, cookies=_YT_COOKIES, timeout=10).text

    resp = _search_youtube(query, max_results=max_results, fetch_fn=_fetch)
    return [
        {
            "video_id": it.video_id,
            "title": it.title,
            "channel": it.source,
            "duration": it.duration,
            "views": it.views,
            "url": it.url,
        }
        for it in resp.items
    ]


def _scrape_first_video_url(query: str) -> str | None:
    videos = _scrape_videos(query, max_results=3)
    return videos[0]["url"] if videos else None

def _extract_video_id(url: str) -> str | None:
    match = re.search(
        r"(?:v=|\/v\/|youtu\.be\/|\/embed\/|\/shorts\/)([A-Za-z0-9_-]{11})", url
    )
    return match.group(1) if match else None


def _is_valid_youtube_url(url: str) -> bool:
    return bool(re.search(r"(youtube\.com|youtu\.be)", url or ""))


def _ask_for_url(prompt_text: str = "YouTube video URL:") -> str | None:
    """Never spawn a blocking Tk modal on background threads; return None so the caller reports missing `url`."""
    return None


def _get_transcript(video_id: str) -> str | None:
    if not _TRANSCRIPT_OK:
        return None
    try:
        transcript_list = YouTubeTranscriptApi.list_transcripts(video_id)
        transcript      = None

        lang_priority = ["en", "tr", "de", "fr", "es", "it", "pt", "ru", "ja", "ko", "ar", "zh"]

        try:
            transcript = transcript_list.find_manually_created_transcript(lang_priority)
        except Exception:
            pass

        if transcript is None:
            try:
                transcript = transcript_list.find_generated_transcript(lang_priority)
            except Exception:
                for t in transcript_list:
                    transcript = t
                    break

        if transcript is None:
            return None

        fetched = transcript.fetch()
        return " ".join(entry["text"] for entry in fetched)

    except Exception as e:
        print(f"[YouTube] ⚠️ Transcript fetch failed: {e}")
        return None


def _summarize_with_gemini(transcript: str, video_url: str) -> str:
    from google.genai import types
    from core import gemini

    max_chars = 80000
    truncated = transcript[:max_chars] + ("..." if len(transcript) > max_chars else "")
    # A whole transcript can be 80k characters, hence the long deadline — but a
    # deadline there is, and the ladder in core/gemini.py picks the model.
    response = gemini.call(
        f"Please summarize this YouTube video transcript:\n\n{truncated}",
        tier=gemini.SMART,
        timeout_ms=60_000,
        config=types.GenerateContentConfig(
            system_instruction=(
                "You are JARVIS, an AI assistant. "
                "Summarize YouTube video transcripts clearly and concisely. "
                "Structure: 1-sentence overview, then 3-5 key points. "
                "Be direct. Address the user as 'sir'. "
                "Match the language of the transcript."
            )
        )
    )
    if response is None:
        return "I couldn't reach Gemini to summarise that transcript, sir."
    return (response.text or "").strip()


def _save_summary(content: str, video_url: str) -> str:
    ts       = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"youtube_summary_{ts}.txt"
    desktop  = Path.home() / "Desktop"
    desktop.mkdir(parents=True, exist_ok=True)
    filepath = desktop / filename

    header = (
        f"JARVIS — YouTube Summary\n"
        f"{'─' * 50}\n"
        f"URL    : {video_url}\n"
        f"Date   : {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
        f"{'─' * 50}\n\n"
    )
    filepath.write_text(header + content, encoding="utf-8")

    try:
        if is_windows():
            subprocess.Popen(["notepad.exe", str(filepath)])
        elif is_mac():
            subprocess.Popen(["open", "-t", str(filepath)])
        else:
            subprocess.Popen(["xdg-open", str(filepath)])
    except Exception as e:
        print(f"[YouTube] ⚠️ Could not open text editor: {e}")

    return str(filepath)


def _scrape_video_info(video_id: str) -> dict:
    if not _REQUESTS_OK:
        return {}
    url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        r    = requests.get(url, headers=HEADERS, timeout=12)
        html = r.text
        info = {}

        for key, pattern in [
            ("title",    r'"title":\{"runs":\[\{"text":"([^"]+)"'),
            ("channel",  r'"ownerChannelName":"([^"]+)"'),
            ("views",    r'"viewCount":"(\d+)"'),
            ("duration", r'"lengthSeconds":"(\d+)"'),
            ("likes",    r'"label":"([0-9,]+ likes)"'),
        ]:
            match = re.search(pattern, html)
            if match:
                raw = match.group(1)
                if key == "views":
                    info[key] = f"{int(raw):,}"
                elif key == "duration":
                    secs = int(raw)
                    info[key] = f"{secs // 60}:{secs % 60:02d}"
                else:
                    info[key] = raw

        return info
    except Exception as e:
        print(f"[YouTube] ⚠️ Info scrape failed: {e}")
        return {}


def _scrape_trending(region: str = "TR", max_results: int = 8) -> list[dict]:
    if not _REQUESTS_OK:
        return []
    url = f"https://www.youtube.com/feed/trending?gl={region.upper()}"
    try:
        r    = requests.get(url, headers=HEADERS, timeout=12)
        html = r.text

        titles   = re.findall(r'"title":\{"runs":\[\{"text":"([^"]+)"\}\]', html)
        channels = re.findall(r'"ownerText":\{"runs":\[\{"text":"([^"]+)"', html)

        results, seen = [], set()
        for i, title in enumerate(titles):
            if title in seen or len(title) < 5:
                continue
            seen.add(title)
            channel = channels[i] if i < len(channels) else "Unknown"
            results.append({"rank": len(results) + 1, "title": title, "channel": channel})
            if len(results) >= max_results:
                break

        return results
    except Exception as e:
        print(f"[YouTube] ⚠️ Trending scrape failed: {e}")
        return []

def _handle_play(parameters: dict, player) -> str:
    from core import outcome

    query = parameters.get("query", "").strip()
    if not query:
        return outcome.failed("youtube_video", "Please tell me what you'd like to watch, sir.")

    if player:
        player.write_log(f"[YouTube] Searching & playing: {query}")

    # Prefer Normal Chrome CDP DOM search & verified playback when remote debugging is active.
    try:
        from actions.browser_control import discover_chrome_cdp
        from core.app_adapters import _YOUTUBE

        diag = discover_chrome_cdp()
        if diag.get("ok"):
            res = _YOUTUBE.search_and_play(query, index=int(parameters.get("index", 1) or 1))
            if res.get("ok"):
                return outcome.done(
                    "youtube_video",
                    action="play",
                    query=query,
                    url=res.get("url", ""),
                    title=res.get("title", ""),
                    channel=res.get("channel", ""),
                    playing=True,
                    verified=True,
                )
            return outcome.failed(
                "youtube_video",
                str(res.get("error") or "YouTube CDP playback failed."),
                query=query,
            )
    except Exception as exc:
        print(f"[YouTube] CDP check skipped/failed: {exc}")

    # If CDP is disabled on Normal Chrome, check whether explicit non-CDP URL handoff or report why
    print(f"[YouTube] 🔍 Scraping first non-Shorts video for: {query}")

    video_url = _scrape_first_video_url(query)

    if video_url:
        print(f"[YouTube] ▶️ Opening in Chrome (unverified playback without CDP): {video_url}")
        _open_url(video_url)
        return outcome.unverified(
            "youtube_video",
            "Opened video in Chrome, but playback could not be verified because Normal Chrome remote debugging "
            "(chrome://inspect/#remote-debugging) is not enabled.",
            query=query,
            url=video_url,
        )

    print("[YouTube] ⚠️ Scrape failed, opening filtered search page")
    fallback_url = (
        f"https://www.youtube.com/results"
        f"?search_query={quote_plus(query)}"
        f"&sp={_YT_VIDEO_FILTER}"
    )
    _open_url(fallback_url)
    return outcome.unverified(
        "youtube_video",
        "Opened YouTube search page (enable chrome://inspect/#remote-debugging for automatic selection & verified playback).",
        query=query,
        url=fallback_url,
    )


def _handle_summarize(parameters: dict, player, speak) -> str:
    from core import outcome

    if not _TRANSCRIPT_OK:
        return outcome.failed("youtube_video", "youtube-transcript-api is not installed.")

    url = str(parameters.get("url") or "").strip()
    if not url:
        return outcome.failed("youtube_video", "Please provide a YouTube `url` to summarize.")
    if not _is_valid_youtube_url(url):
        return outcome.failed("youtube_video", "That doesn't appear to be a valid YouTube URL.")

    video_id = _extract_video_id(url)
    if not video_id:
        return "Could not extract video ID from that URL, sir."

    if player:
        player.write_log(f"[YouTube] Summarizing: {url}")
    if speak:
        speak("Fetching the transcript now, sir. One moment.")

    transcript = _get_transcript(video_id)
    if not transcript:
        return "I couldn't retrieve a transcript for that video, sir."

    if speak:
        speak("Transcript retrieved. Generating summary now.")

    try:
        summary = _summarize_with_gemini(transcript, url)
    except Exception as e:
        return f"Summary generation failed, sir: {e}"

    if speak:
        speak(summary)

    if parameters.get("save", False):
        saved_path = _save_summary(summary, url)
        return f"Summary complete and saved to Desktop: {saved_path}"

    return summary


def _handle_get_info(parameters: dict, player, speak) -> str:
    url = parameters.get("url", "").strip()
    if not url:
        url = _ask_for_url("Please paste the YouTube video URL:")
    if not url or not _is_valid_youtube_url(url):
        return "Please provide a valid YouTube URL, sir."

    video_id = _extract_video_id(url)
    if not video_id:
        return "Could not extract video ID, sir."

    if player:
        player.write_log(f"[YouTube] Getting info: {url}")

    info = _scrape_video_info(video_id)
    if not info:
        return "Could not retrieve video information, sir."

    lines = [
        f"{key.capitalize()}: {info[key]}"
        for key in ("title", "channel", "views", "duration", "likes")
        if key in info
    ]
    result = "\n".join(lines)

    if speak:
        speak(f"Here's the video info, sir. {result.replace(chr(10), '. ')}")

    return result


def _handle_trending(parameters: dict, player, speak) -> str:
    region = parameters.get("region", "TR").upper()

    if player:
        player.write_log(f"[YouTube] Trending: {region}")

    trending = _scrape_trending(region=region, max_results=8)
    if not trending:
        return f"Could not fetch trending videos for region {region}, sir."

    lines  = [f"Top trending videos in {region}:"]
    lines += [f"{v['rank']}. {v['title']} — {v['channel']}" for v in trending]
    result = "\n".join(lines)

    if speak:
        top3   = trending[:3]
        spoken = "Here are the top trending videos, sir. " + ". ".join(
            f"Number {v['rank']}: {v['title']} by {v['channel']}" for v in top3
        )
        speak(spoken)

    return result

_YT_COOKIES = {
    "CONSENT": "YES+cb.20210328-17-p0.en+FX+667",
    "SOCS": "CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiA_LyaBg",
}


def _handle_search(parameters: dict, player, speak=None) -> str:
    from core import outcome

    query = str(parameters.get("query") or "").strip()
    if not query:
        return outcome.failed("youtube_video", "no search query was given")

    open_browser = bool(parameters.get("open_browser", True))
    if player:
        player.write_log(f"[YouTube] Searching: {query}")

    videos = _scrape_videos(query, max_results=5)
    search_url = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
    if open_browser:
        _open_url(search_url)

    if not videos:
        return outcome.done(
            "youtube_video",
            action="search",
            query=query,
            opened_browser=open_browser,
            url=search_url,
            detail="Opened YouTube search results page.",
        )

    lines = [f"YouTube search results for: {query}"]
    for i, v in enumerate(videos, 1):
        meta = " · ".join(p for p in (v["channel"], v["duration"], v["views"]) if p)
        lines.append(f"{i}. {v['title']}" + (f" ({meta})" if meta else ""))
        lines.append(f"   {v['url']}")
    return outcome.untrusted("youtube", "\n".join(lines))


def _handle_player_control(parameters: dict, player, speak=None) -> str:
    from core import outcome
    from core.app_adapters import _YOUTUBE

    act = str(parameters.get("action") or "").strip().lower()
    if act == "section":
        sec = str(parameters.get("section") or parameters.get("query") or "home").strip().lower()
        res = _YOUTUBE.player_command("section", value=sec)  # type: ignore[arg-type]
    elif act == "seek":
        secs = float(parameters.get("seconds", parameters.get("amount", 10)) or 10)
        res = _YOUTUBE.player_command("seek", value=secs)
    elif act in ("play_pause", "next", "mute"):
        res = _YOUTUBE.player_command(act)
    else:
        return outcome.failed("youtube_video", f"Unknown YouTube player command: {act}")
    if res.get("ok"):
        return outcome.done("youtube_video", action=act, **{k: v for k, v in res.items() if k != "ok"})
    return outcome.failed("youtube_video", str(res.get("error") or f"YouTube {act} failed."))


_ACTION_MAP = {
    "play":       _handle_play,
    "search":     _handle_search,
    "summarize":  _handle_summarize,
    "get_info":   _handle_get_info,
    "trending":   _handle_trending,
    "play_pause": _handle_player_control,
    "seek":       _handle_player_control,
    "next":       _handle_player_control,
    "mute":       _handle_player_control,
    "section":    _handle_player_control,
}


def youtube_video(
    parameters:     dict,
    response=None,
    player=None,
    session_memory=None,
    speak=None,
) -> str:
    params = parameters or {}
    action = params.get("action", "play").lower().strip()

    if player:
        player.write_log(f"[YouTube] Action: {action}")
    print(f"[YouTube] ▶️  Action: {action}  Params: {params}")

    handler = _ACTION_MAP.get(action)
    if handler is None:
        return (
            f"Unknown YouTube action: '{action}'. "
            "Available: play, search, summarize, get_info, trending."
        )

    try:
        if action == "play":
            return handler(params, player) or "Done."
        return handler(params, player, speak) or "Done."
    except Exception as e:
        print(f"[YouTube] ❌ Error in {action}: {e}")
        return f"YouTube {action} failed, sir: {e}"


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "youtube_video",
    "description": (
        "Searches YouTube, plays videos, summarizes transcripts, gets video info, "
        "or lists trending videos. Use action='search' whenever the user asks to "
        "search YouTube (returns top matching titles/links and opens the search "
        "page cleanly), and action='play' to open and play the top video match."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "play | search | play_pause | seek | next | mute | section | summarize | get_info | trending (default: play)"
            },
            "index": {
                "type": "INTEGER",
                "description": "1-based video result index for action='play' (default: 1)"
            },
            "seconds": {
                "type": "NUMBER",
                "description": "Signed seconds for action='seek' (e.g. -20 or 15)"
            },
            "section": {
                "type": "STRING",
                "description": "home | shorts | subscriptions | history (for action='section')"
            },
            "query": {
                "type": "STRING",
                "description": "Search query for play or search actions"
            },
            "open_browser": {
                "type": "BOOLEAN",
                "description": "For action='search': also open the YouTube search page in browser (default true)"
            },
            "save": {
                "type": "BOOLEAN",
                "description": "Save summary to Notepad (summarize only)"
            },
            "region": {
                "type": "STRING",
                "description": "Country code for trending e.g. TR, US"
            },
            "url": {
                "type": "STRING",
                "description": "Video URL for get_info action"
            }
        },
        "required": []
    },
    "handler": youtube_video,
}
