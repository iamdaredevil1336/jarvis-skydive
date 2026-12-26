import json
import urllib.request
import webbrowser
from urllib.parse import quote, quote_plus


def _fetch_wttr_forecast(city: str, when: str) -> str:
    """Fetch live temperature & forecast summary from wttr.in without popping browser tabs."""
    url = f"https://wttr.in/{quote(city)}?format=j1"
    req = urllib.request.Request(url, headers={"User-Agent": "curl/8.0"})
    with urllib.request.urlopen(req, timeout=4.5) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    cur = (data.get("current_condition") or [{}])[0]
    temp_c = cur.get("temp_C", "?")
    feels_c = cur.get("FeelsLikeC", "?")
    humidity = cur.get("humidity", "?")
    wind_kmph = cur.get("windspeedKmph", "?")
    desc_list = cur.get("weatherDesc") or [{}]
    desc = (desc_list[0] or {}).get("value", "") if isinstance(desc_list[0], dict) else ""

    low_when = when.lower()
    days = data.get("weather") or []
    day_idx = 1 if ("tomorrow" in low_when and len(days) > 1) else 0
    day = days[day_idx] if day_idx < len(days) else {}
    min_c = day.get("mintempC", "?")
    max_c = day.get("maxtempC", "?")
    if day_idx == 1 and day:
        hourly = day.get("hourly") or []
        noon = hourly[len(hourly) // 2] if hourly else {}
        n_desc = ((noon.get("weatherDesc") or [{}])[0] or {}).get("value", desc)
        return (
            f"Forecast for {city} tomorrow: {n_desc or desc}, "
            f"high {max_c}°C, low {min_c}°C."
        )
    return (
        f"Weather in {city} ({when}): {desc}, {temp_c}°C (feels like {feels_c}°C), "
        f"humidity {humidity}%, wind {wind_kmph} km/h. Today's range: {min_c}°C to {max_c}°C."
    )


def weather_action(
    parameters: dict,
    player=None,
    session_memory=None,
) -> str:
    city = (parameters or {}).get("city")
    when = (parameters or {}).get("time", "today")

    if not city or not isinstance(city, str) or not city.strip():
        msg = "Sir, the city is missing for the weather report."
        _log(msg, player)
        return msg

    city = city.strip()
    when = (when or "today").strip()
    search_query = f"weather in {city} {when}"

    msg = ""
    try:
        msg = _fetch_wttr_forecast(city, when)
    except Exception:
        msg = ""

    if not msg:
        url = f"https://www.google.com/search?q={quote_plus(search_query)}"
        try:
            opened = webbrowser.open(url)
            if not opened:
                raise RuntimeError("webbrowser.open returned False")
            msg = f"Opened live weather forecast for {city}, {when}."
        except Exception as e:
            msg = f"Sir, I couldn't fetch or open the weather report: {e}"

    _log(msg, player)

    if session_memory:
        try:
            session_memory.set_last_search(query=search_query, response=msg)
        except Exception:
            pass

    return msg


def _log(message: str, player=None) -> None:
    print(f"[Weather] {message}")
    if player:
        try:
            player.write_log(f"JARVIS: {message}")
        except Exception:
            pass


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "weather_report",
    "description": "Fetches and speaks the live weather report/forecast for a city.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "city": {
                "type": "STRING",
                "description": "City name"
            },
            "time": {
                "type": "STRING",
                "description": "Optional timeframe, e.g. 'today', 'tomorrow', 'this weekend' (default 'today')"
            }
        },
        "required": [
            "city"
        ]
    },
    "handler": weather_action,
}
