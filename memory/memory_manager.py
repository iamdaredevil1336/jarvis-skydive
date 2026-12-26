"""
memory/memory_manager.py — SQLite + FTS5 backed long-term & episodic memory.

Upgrades Mark LVII's flat JSON store into a WAL-mode SQLite database
(`memory/jarvis_memory.db`) with FTS5 full-text indexing, hit/importance
ranking, and episodic workflow memory (`task_episodes`), while remaining 100%
API-compatible with all existing callers and syncing cleanly to `long_term.json`.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from threading import RLock


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR = get_base_dir()
MEMORY_PATH = BASE_DIR / "memory" / "long_term.json"
DB_PATH = BASE_DIR / "memory" / "jarvis_memory.db"
_lock = RLock()
MAX_VALUE_LENGTH = 380

MEMORY_MAX_CHARS = 400_000
PROMPT_CORE_CHARS = 960
PROMPT_INDEX_CHARS = 440
PROMPT_EPISODE_CHARS = 360
PROMPT_MAX_PER_CATEGORY = 6

VALID_CATEGORIES = ("identity", "preferences", "projects", "relationships", "wishes", "notes")
_SESSION_MAX = 5
_EPISODE_MAX = 200
_trim_notifier = None
_migrated_for: str | None = None
_conn: sqlite3.Connection | None = None
_conn_db: str | None = None


def close_db() -> None:
    """Close cached SQLite connection (safe to call on shutdown or path change)."""
    global _conn, _conn_db
    with _lock:
        if _conn is not None:
            try:
                _conn.close()
            except Exception:
                pass
            _conn = None
            _conn_db = None


def _empty_memory() -> dict:
    return {cat: {} for cat in VALID_CATEGORIES}


def set_trim_notifier(fn) -> None:
    """Register a callable(str) that surfaces trims to the user."""
    global _trim_notifier
    _trim_notifier = fn


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _truncate_value(val: str) -> str:
    if isinstance(val, str) and len(val) > MAX_VALUE_LENGTH:
        return val[:MAX_VALUE_LENGTH].rstrip() + "…"
    return val


def _entry_value(entry) -> str:
    if isinstance(entry, dict):
        return str(entry.get("value", "") or "").strip()
    return str(entry or "").strip()


def _pretty(key: str) -> str:
    return key.replace("_", " ").strip()


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS facts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            category    TEXT NOT NULL,
            key         TEXT NOT NULL,
            value       TEXT NOT NULL,
            tags        TEXT NOT NULL DEFAULT '',
            importance  INTEGER NOT NULL DEFAULT 1,
            hits        INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL,
            UNIQUE(category, key)
        );
        """
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
            category, key, value, tags,
            content='facts', content_rowid='id',
            tokenize='unicode61'
        );
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
            INSERT INTO facts_fts(rowid, category, key, value, tags)
            VALUES (new.id, new.category, new.key, new.value, new.tags);
        END;
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
            INSERT INTO facts_fts(facts_fts, rowid, category, key, value, tags)
            VALUES ('delete', old.id, old.category, old.key, old.value, old.tags);
        END;
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON facts BEGIN
            INSERT INTO facts_fts(facts_fts, rowid, category, key, value, tags)
            VALUES ('delete', old.id, old.category, old.key, old.value, old.tags);
            INSERT INTO facts_fts(rowid, category, key, value, tags)
            VALUES (new.id, new.category, new.key, new.value, new.tags);
        END;
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            date        TEXT NOT NULL,
            summary     TEXT NOT NULL,
            language    TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS task_episodes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            goal        TEXT NOT NULL,
            mode_used   TEXT NOT NULL,
            app_name    TEXT NOT NULL DEFAULT '',
            outcome     TEXT NOT NULL DEFAULT 'done',
            steps_json  TEXT NOT NULL DEFAULT '[]',
            created_at  TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
            goal, mode_used, app_name, outcome, steps_json,
            content='task_episodes', content_rowid='id',
            tokenize='unicode61'
        );
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS episodes_ai AFTER INSERT ON task_episodes BEGIN
            INSERT INTO episodes_fts(rowid, goal, mode_used, app_name, outcome, steps_json)
            VALUES (new.id, new.goal, new.mode_used, new.app_name, new.outcome, new.steps_json);
        END;
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS episodes_ad AFTER DELETE ON task_episodes BEGIN
            INSERT INTO episodes_fts(episodes_fts, rowid, goal, mode_used, app_name, outcome, steps_json)
            VALUES ('delete', old.id, old.goal, old.mode_used, old.app_name, old.outcome, old.steps_json);
        END;
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS episodes_au AFTER UPDATE ON task_episodes BEGIN
            INSERT INTO episodes_fts(episodes_fts, rowid, goal, mode_used, app_name, outcome, steps_json)
            VALUES ('delete', old.id, old.goal, old.mode_used, old.app_name, old.outcome, old.steps_json);
            INSERT INTO episodes_fts(rowid, goal, mode_used, app_name, outcome, steps_json)
            VALUES (new.id, new.goal, new.mode_used, new.app_name, new.outcome, new.steps_json);
        END;
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_profiles (
            app_name            TEXT PRIMARY KEY,
            exe_name            TEXT NOT NULL DEFAULT '',
            adapter_name        TEXT NOT NULL DEFAULT '',
            known_controls_json TEXT NOT NULL DEFAULT '{}',
            layout_hints_json   TEXT NOT NULL DEFAULT '{}',
            notes               TEXT NOT NULL DEFAULT '',
            uses                INTEGER NOT NULL DEFAULT 1,
            updated_at          TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS workflow_patterns (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            goal_norm        TEXT NOT NULL,
            app_name         TEXT NOT NULL DEFAULT '',
            intent           TEXT NOT NULL DEFAULT 'act',
            steps_json       TEXT NOT NULL DEFAULT '[]',
            success_count    INTEGER NOT NULL DEFAULT 0,
            fail_count       INTEGER NOT NULL DEFAULT 0,
            last_verified_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_workflow_app_goal ON workflow_patterns(app_name, goal_norm);"
    )
    try:
        conn.execute(
            "DELETE FROM workflow_patterns WHERE id NOT IN "
            "(SELECT MAX(id) FROM workflow_patterns GROUP BY goal_norm, app_name)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_workflow_unique ON workflow_patterns(goal_norm, app_name);"
        )
    except Exception:
        pass
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS error_recoveries (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            app_name          TEXT NOT NULL DEFAULT '',
            error_pattern     TEXT NOT NULL,
            recovery_strategy TEXT NOT NULL,
            success_count     INTEGER NOT NULL DEFAULT 1,
            updated_at        TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_recovery_app ON error_recoveries(app_name);"
    )
    conn.commit()
    return conn


def _ensure_ready() -> sqlite3.Connection:
    """Return cached DB connection and import legacy long_term.json if empty."""
    global _migrated_for, _conn, _conn_db
    db_key = str(DB_PATH.resolve())
    if _conn is not None and _conn_db != db_key:
        try:
            _conn.close()
        except Exception:
            pass
        _conn = None
        _conn_db = None
    if _conn is None:
        _conn = _connect()
        _conn_db = db_key
    conn = _conn
    if _migrated_for != db_key:
        _migrated_for = db_key
        try:
            count_facts = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
            count_sess = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            if count_facts == 0 and count_sess == 0 and MEMORY_PATH.exists():
                raw = json.loads(MEMORY_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    _import_json_dict(conn, raw)
        except Exception as e:
            print(f"[Memory] ⚠️ DB migration warning: {e}")
    return conn


def _flatten_updates(updates: dict, prefix: str = "") -> list[tuple[str, str, int, str]]:
    """Flatten nested dict updates into (key, value, importance, tags) tuples."""
    rows: list[tuple[str, str, int, str]] = []
    for key, val in updates.items():
        if val is None:
            continue
        if isinstance(val, str) and not val.strip():
            continue
        full_key = f"{prefix}_{key}" if prefix else str(key)
        if isinstance(val, dict) and "value" not in val:
            rows.extend(_flatten_updates(val, full_key))
        else:
            raw_v = val["value"] if isinstance(val, dict) else val
            sval = _truncate_value(str(raw_v or "").strip())
            if not sval:
                continue
            imp = int(val.get("importance", 1)) if isinstance(val, dict) else 1
            tags = str(val.get("tags", "")) if isinstance(val, dict) else ""
            rows.append((full_key, sval, max(1, min(5, imp)), tags))
    return rows


def _import_json_dict(conn: sqlite3.Connection, data: dict) -> None:
    now = _now_iso()
    for cat in VALID_CATEGORIES:
        items = data.get(cat)
        if not isinstance(items, dict):
            continue
        for key, entry in items.items():
            if isinstance(entry, dict) and "value" not in entry:
                for subk, subv, imp, tags in _flatten_updates(entry, str(key)):
                    conn.execute(
                        """
                        INSERT INTO facts(category, key, value, tags, importance, hits, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                        ON CONFLICT(category, key) DO UPDATE SET
                            value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (cat, subk, subv, tags, imp, now, now),
                    )
            else:
                val = _truncate_value(_entry_value(entry))
                if not val:
                    continue
                upd = (entry.get("updated", "") if isinstance(entry, dict) else "") or _today_str()
                imp = int(entry.get("importance", 1)) if isinstance(entry, dict) else 1
                tags = str(entry.get("tags", "")) if isinstance(entry, dict) else ""
                conn.execute(
                    """
                    INSERT INTO facts(category, key, value, tags, importance, hits, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                    ON CONFLICT(category, key) DO UPDATE SET
                        value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (cat, str(key), val, tags, max(1, min(5, imp)), upd, upd),
                )
    sessions = data.get("sessions", [])
    if isinstance(sessions, list):
        for s in sessions[-_SESSION_MAX:]:
            if isinstance(s, dict) and s.get("summary"):
                conn.execute(
                    "INSERT INTO sessions(date, summary, language, created_at) VALUES (?, ?, ?, ?)",
                    (
                        str(s.get("date") or _today_str()),
                        str(s.get("summary"))[:280],
                        str(s.get("language") or ""),
                        now,
                    ),
                )
    conn.commit()


def _export_to_dict(conn: sqlite3.Connection) -> dict:
    out = _empty_memory()
    for row in conn.execute(
        "SELECT category, key, value, updated_at, importance, hits FROM facts ORDER BY category, key"
    ):
        cat = row["category"] if row["category"] in VALID_CATEGORIES else "notes"
        upd = str(row["updated_at"] or _today_str())[:10]
        entry = {
            "value": row["value"],
            "updated": upd,
        }
        if int(row["importance"] or 1) > 1:
            entry["importance"] = int(row["importance"])
        if int(row["hits"] or 0) > 0:
            entry["hits"] = int(row["hits"])
        out[cat][row["key"]] = entry

    sess_rows = conn.execute(
        "SELECT date, summary, language FROM sessions ORDER BY id ASC"
    ).fetchall()
    if sess_rows:
        sessions = []
        for r in sess_rows[-_SESSION_MAX:]:
            s = {"date": r["date"], "summary": r["summary"]}
            if r["language"]:
                s["language"] = r["language"]
            sessions.append(s)
        out["sessions"] = sessions
    return out


def _sync_json_snapshot(conn: sqlite3.Connection) -> None:
    """Write atomic mirror to long_term.json for backwards compatibility."""
    data = _export_to_dict(conn)
    MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = MEMORY_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(MEMORY_PATH)


def load_memory() -> dict:
    with _lock:
        conn = _ensure_ready()
        return _export_to_dict(conn)


def save_memory(memory: dict) -> None:
    if not isinstance(memory, dict):
        return
    with _lock:
        conn = _ensure_ready()
        conn.execute("DELETE FROM facts")
        conn.execute("DELETE FROM sessions")
        _import_json_dict(conn, memory)
        _sync_json_snapshot(conn)


def update_memory(memory_update: dict) -> dict:
    if not isinstance(memory_update, dict) or not memory_update:
        return load_memory()
    with _lock:
        conn = _ensure_ready()
        now = _now_iso()
        changed_cats: list[str] = []
        for cat, payload in memory_update.items():
            target_cat = cat if cat in VALID_CATEGORIES else "notes"
            if not isinstance(payload, dict):
                continue
            for flat_key, sval, imp, tags in _flatten_updates(payload):
                existing = conn.execute(
                    "SELECT value, importance, tags FROM facts WHERE category=? AND key=?",
                    (target_cat, flat_key),
                ).fetchone()
                if existing and existing["value"] == sval and int(existing["importance"]) == imp and existing["tags"] == tags:
                    continue
                conn.execute(
                    """
                    INSERT INTO facts(category, key, value, tags, importance, hits, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                    ON CONFLICT(category, key) DO UPDATE SET
                        value=excluded.value,
                        tags=CASE WHEN excluded.tags != '' THEN excluded.tags ELSE facts.tags END,
                        importance=MAX(facts.importance, excluded.importance),
                        updated_at=excluded.updated_at
                    """,
                    (target_cat, flat_key, sval, tags, imp, now, now),
                )
                if target_cat not in changed_cats:
                    changed_cats.append(target_cat)
        if changed_cats:
            conn.commit()
            _sync_json_snapshot(conn)
            print(f"[Memory] 💾 Saved (SQLite): {changed_cats}")
        return _export_to_dict(conn)


_CATEGORY_LABELS = {
    "preferences": "Preferences",
    "projects": "Active projects / goals",
    "relationships": "People in their life",
    "wishes": "Wishes / plans",
    "notes": "Notes",
}

_IDENTITY_FIELDS = [
    "name", "age", "birthday", "city", "job",
    "language", "school", "nationality",
]


def format_memory_for_prompt(memory: dict | None) -> str:
    """Build compact prompt memory block + key index + recent learned workflows."""
    if not memory:
        return ""

    core_lines: list[str] = []
    identity = memory.get("identity", {}) or {}
    for field in _IDENTITY_FIELDS:
        val = _entry_value(identity.get(field))
        if not val:
            continue
        if field == "language":
            core_lines.append(
                f"Has spoken to you in: {val} (an observation about the past — "
                f"always answer in the language of their CURRENT message)"
            )
        else:
            core_lines.append(f"{field.title()}: {val}")
    for key, entry in identity.items():
        if key in _IDENTITY_FIELDS:
            continue
        val = _entry_value(entry)
        if val:
            core_lines.append(f"{_pretty(key).title()}: {val}")

    rest: list[tuple[int, int, str, str, str, str]] = []
    for cat in _CATEGORY_LABELS:
        for key, entry in (memory.get(cat, {}) or {}).items():
            val = _entry_value(entry)
            if not val:
                continue
            updated = (entry.get("updated", "") if isinstance(entry, dict) else "") or "0000-00-00"
            imp = int(entry.get("importance", 1)) if isinstance(entry, dict) else 1
            hits = int(entry.get("hits", 0)) if isinstance(entry, dict) else 0
            rest.append((imp, hits, updated, cat, key, val))
    # Sort by importance, then recall frequency, then recency.
    rest.sort(key=lambda t: (t[0], min(10, t[1]), t[2]), reverse=True)

    used = sum(len(l) + 1 for l in core_lines)
    shown: dict[str, list[str]] = {}
    overflow: dict[str, list[str]] = {}

    per_cat_used: dict[str, int] = {}
    for _imp, _hits, _upd, cat, key, val in rest:
        line = f"  - {_pretty(key).title()}: {val}"
        if (
            per_cat_used.get(cat, 0) < PROMPT_MAX_PER_CATEGORY
            and used + len(line) + 1 <= PROMPT_CORE_CHARS
        ):
            shown.setdefault(cat, []).append(line)
            per_cat_used[cat] = per_cat_used.get(cat, 0) + 1
            used += len(line) + 1
        else:
            overflow.setdefault(cat, []).append(_pretty(key))

    indexed: list[str] = []
    if overflow:
        cats = [c for c in _CATEGORY_LABELS if overflow.get(c)]
        cursor = {c: 0 for c in cats}
        while cats:
            for cat in list(cats):
                i = cursor[cat]
                if i >= len(overflow[cat]):
                    cats.remove(cat)
                    continue
                indexed.append(overflow[cat][i])
                cursor[cat] = i + 1

    for cat, label in _CATEGORY_LABELS.items():
        if shown.get(cat):
            core_lines.append("")
            core_lines.append(f"{label}:")
            core_lines.extend(shown[cat])

    ep_lines = _recent_episode_lines(budget=PROMPT_EPISODE_CHARS)

    if not core_lines and not indexed and not ep_lines:
        return ""

    out = [
        "[WHAT YOU KNOW ABOUT THIS PERSON — use naturally, never recite like a list]",
        *core_lines,
    ]
    if ep_lines:
        out.append("")
        out.append("[RECENT TASK WORKFLOWS — reuse patterns unless the user asks differently]")
        out.extend(ep_lines)

    if indexed:
        budget, names = PROMPT_INDEX_CHARS, []
        for n in indexed:
            if budget - len(n) - 2 < 0:
                break
            names.append(n)
            budget -= len(n) + 2
        if names:
            out.append("")
            out.append(
                "[ALSO REMEMBERED — values not shown here. Call recall_memory "
                "with a keyword to read any of these before saying you do not know]"
            )
            out.append(
                ", ".join(names)
                + (f" (+{len(indexed) - len(names)} more)" if len(indexed) > len(names) else "")
            )

    return "\n".join(out) + "\n"


def _recent_episode_lines(budget: int = PROMPT_EPISODE_CHARS) -> list[str]:
    with _lock:
        conn = _ensure_ready()
        rows = conn.execute(
            "SELECT goal, mode_used, app_name, outcome, steps_json FROM task_episodes "
            "WHERE outcome='done' ORDER BY id DESC LIMIT 12"
        ).fetchall()
    lines: list[str] = []
    used = 0
    for r in rows:
        app_raw = str(r["app_name"] or "").strip()
        goal_raw = str(r["goal"] or "").strip()
        if not goal_raw or app_raw.lower() == "app.exe" or "test" in goal_raw.lower():
            continue
        steps_list = []
        try:
            steps_list = json.loads(r["steps_json"] or "[]")
        except Exception:
            steps_list = []
        step_tail = ""
        if isinstance(steps_list, list) and len(steps_list) > 1:
            step_tail = f" [{len(steps_list)} steps]"
        app = f" [{app_raw}]" if app_raw else ""
        line = f"  - {goal_raw} ({r['mode_used']}{app}){step_tail}"
        if used + len(line) + 1 > budget:
            break
        lines.append(line)
        used += len(line) + 1
    return lines


def _fts_query(words: list[str]) -> str:
    safe = [re.sub(r"[^\w]", "", w) for w in words]
    tokens = [f'"{t}"*' for t in safe if len(t) >= 2]
    return " OR ".join(tokens)


def search_memory(query: str, limit: int = 8) -> str:
    """FTS5 + fallback lexical search across stored facts and learned task episodes."""
    q = (query or "").strip()
    limit = max(1, int(limit or 8))
    with _lock:
        conn = _ensure_ready()
        if not q:
            fact_rows = conn.execute(
                "SELECT id, category, key, value FROM facts "
                "ORDER BY importance DESC, hits DESC, updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            total_facts = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
            ep_rows = conn.execute(
                "SELECT goal, mode_used, app_name, outcome FROM task_episodes "
                "ORDER BY id DESC LIMIT 4"
            ).fetchall()
        else:
            words = [w for w in re.split(r"[^\w]+", q.lower()) if len(w) > 1]
            fts_q = _fts_query(words)
            fact_rows = []
            if fts_q:
                try:
                    fact_rows = conn.execute(
                        "SELECT f.id, f.category, f.key, f.value, bm25(facts_fts) AS rank "
                        "FROM facts_fts JOIN facts f ON facts_fts.rowid = f.id "
                        "WHERE facts_fts MATCH ? "
                        "ORDER BY rank ASC, f.importance DESC, f.hits DESC LIMIT ?",
                        (fts_q, limit),
                    ).fetchall()
                except sqlite3.OperationalError:
                    fact_rows = []
            if not fact_rows:
                like = f"%{q.lower()}%"
                fact_rows = conn.execute(
                    "SELECT id, category, key, value FROM facts "
                    "WHERE lower(key) LIKE ? OR lower(value) LIKE ? OR lower(category) LIKE ? OR lower(tags) LIKE ? "
                    "ORDER BY importance DESC, hits DESC, updated_at DESC LIMIT ?",
                    (like, like, like, like, limit),
                ).fetchall()
            total_facts = len(fact_rows)

            ep_rows = []
            if fts_q:
                try:
                    ep_rows = conn.execute(
                        "SELECT e.goal, e.mode_used, e.app_name, e.outcome "
                        "FROM episodes_fts JOIN task_episodes e ON episodes_fts.rowid = e.id "
                        "WHERE episodes_fts MATCH ? ORDER BY bm25(episodes_fts) ASC LIMIT 4",
                        (fts_q,),
                    ).fetchall()
                except sqlite3.OperationalError:
                    ep_rows = []
            if not ep_rows:
                like = f"%{q.lower()}%"
                ep_rows = conn.execute(
                    "SELECT goal, mode_used, app_name, outcome FROM task_episodes "
                    "WHERE lower(goal) LIKE ? OR lower(app_name) LIKE ? OR lower(steps_json) LIKE ? "
                    "ORDER BY id DESC LIMIT 4",
                    (like, like, like),
                ).fetchall()

    if not fact_rows and not ep_rows:
        return (
            f"Nothing stored about '{query}'."
            if q
            else "I have not stored anything about this person yet."
        )

    parts: list[str] = []
    if fact_rows:
        head = f"Stored facts matching '{query}':" if q else "Everything currently stored:"
        lines = [f"{r['category']}/{_pretty(r['key'])}: {r['value']}" for r in fact_rows]
        if not q and total_facts > len(lines):
            lines.append(f"(+{total_facts - len(lines)} more — search with a narrower keyword)")
        parts.append(head + "\n" + "\n".join(lines))

    if ep_rows:
        ep_lines = [
            f"- {r['goal']} [mode={r['mode_used']}, app={r['app_name'] or 'desktop'}, outcome={r['outcome']}]"
            for r in ep_rows
        ]
        parts.append("Learned task history:\n" + "\n".join(ep_lines))

    return "\n\n".join(parts)


def record_task_episode(
    goal: str,
    *,
    mode_used: str = "auto",
    app_name: str = "",
    outcome_status: str = "done",
    steps: list[str] | None = None,
) -> None:
    """Persist a completed or attempted desktop task workflow to SQLite."""
    clean_goal = str(goal or "").strip()[:180]
    if not clean_goal:
        return
    with _lock:
        conn = _ensure_ready()
        conn.execute(
            "INSERT INTO task_episodes(goal, mode_used, app_name, outcome, steps_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                clean_goal,
                str(mode_used or "auto")[:24],
                str(app_name or "")[:64],
                str(outcome_status or "done")[:24],
                json.dumps(list(steps or [])[:12], ensure_ascii=False),
                _now_iso(),
            ),
        )
        # Prune oldest episodes past _EPISODE_MAX.
        conn.execute(
            "DELETE FROM task_episodes WHERE id NOT IN "
            "(SELECT id FROM task_episodes ORDER BY id DESC LIMIT ?)",
            (_EPISODE_MAX,),
        )
        conn.commit()


def recall_task_episodes(query: str = "", limit: int = 5) -> list[dict]:
    """Return structured recent/matching desktop workflows."""
    q = (query or "").strip()
    limit = max(1, int(limit or 5))
    with _lock:
        conn = _ensure_ready()
        if not q:
            rows = conn.execute(
                "SELECT goal, mode_used, app_name, outcome, steps_json, created_at "
                "FROM task_episodes ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            like = f"%{q.lower()}%"
            rows = conn.execute(
                "SELECT goal, mode_used, app_name, outcome, steps_json, created_at "
                "FROM task_episodes "
                "WHERE lower(goal) LIKE ? OR lower(app_name) LIKE ? OR lower(steps_json) LIKE ? "
                "ORDER BY id DESC LIMIT ?",
                (like, like, like, limit),
            ).fetchall()
    return [
        {
            "goal": r["goal"],
            "mode_used": r["mode_used"],
            "app_name": r["app_name"],
            "outcome": r["outcome"],
            "steps": json.loads(r["steps_json"] or "[]"),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Application Knowledge, Semantic Workflow & Error-Recovery Memory (Stage f)
# ─────────────────────────────────────────────────────────────────────────────

def save_app_profile(
    app_name: str,
    *,
    exe_name: str = "",
    adapter_name: str = "",
    known_controls: dict[str, Any] | None = None,
    layout_hints: dict[str, Any] | None = None,
    notes: str = "",
) -> None:
    """Persist semantic app profile metadata (controls, adapter, layout hints — no raw coords)."""
    clean_app = str(app_name or "").strip().lower()[:64]
    if not clean_app:
        return
    now = _now_iso()
    with _lock:
        conn = _ensure_ready()
        row = conn.execute(
            "SELECT exe_name, adapter_name, known_controls_json, layout_hints_json, notes, uses "
            "FROM app_profiles WHERE app_name=?",
            (clean_app,),
        ).fetchone()
        if row is not None:
            merged_ctrls = json.loads(row["known_controls_json"] or "{}")
            if isinstance(known_controls, dict):
                merged_ctrls.update(known_controls)
            merged_layout = json.loads(row["layout_hints_json"] or "{}")
            if isinstance(layout_hints, dict):
                merged_layout.update(layout_hints)
            conn.execute(
                """
                UPDATE app_profiles
                SET exe_name=?, adapter_name=?, known_controls_json=?, layout_hints_json=?,
                    notes=?, uses=?, updated_at=?
                WHERE app_name=?
                """,
                (
                    str(exe_name or row["exe_name"])[:64],
                    str(adapter_name or row["adapter_name"])[:64],
                    json.dumps(merged_ctrls, ensure_ascii=False),
                    json.dumps(merged_layout, ensure_ascii=False),
                    str(notes or row["notes"])[:400],
                    int(row["uses"] or 0) + 1,
                    now,
                    clean_app,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO app_profiles(app_name, exe_name, adapter_name, known_controls_json,
                                         layout_hints_json, notes, uses, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    clean_app,
                    str(exe_name or "")[:64],
                    str(adapter_name or "")[:64],
                    json.dumps(known_controls or {}, ensure_ascii=False),
                    json.dumps(layout_hints or {}, ensure_ascii=False),
                    str(notes or "")[:400],
                    now,
                ),
            )
        conn.commit()


def get_app_profile(app_name: str) -> dict[str, Any] | None:
    clean_app = str(app_name or "").strip().lower()[:64]
    if not clean_app:
        return None
    with _lock:
        conn = _ensure_ready()
        row = conn.execute(
            "SELECT app_name, exe_name, adapter_name, known_controls_json, layout_hints_json, notes, uses, updated_at "
            "FROM app_profiles WHERE app_name=?",
            (clean_app,),
        ).fetchone()
    if row is None:
        return None
    return {
        "app_name": row["app_name"],
        "exe_name": row["exe_name"],
        "adapter_name": row["adapter_name"],
        "known_controls": json.loads(row["known_controls_json"] or "{}"),
        "layout_hints": json.loads(row["layout_hints_json"] or "{}"),
        "notes": row["notes"],
        "uses": int(row["uses"] or 1),
        "updated_at": row["updated_at"],
    }


def record_workflow_pattern(
    goal: str,
    *,
    app_name: str = "",
    intent: str = "act",
    steps: list[dict[str, Any]] | list[str] | None = None,
    ok: bool = True,
) -> None:
    """Save or update a semantic workflow pattern (sanitized of fragile raw screen coordinates)."""
    norm = " ".join(str(goal or "").strip().lower().split())[:160]
    if not norm:
        return
    clean_app = str(app_name or "").strip().lower()[:64]
    clean_steps: list[Any] = []
    for st in (steps or [])[:12]:
        if isinstance(st, dict):
            item = {
                k: v for k, v in st.items()
                if k in ("action", "target_text", "role", "selector", "keys", "target", "mode", "target_origin")
            }
            if item:
                clean_steps.append(item)
        else:
            s = str(st or "").strip()
            if s:
                clean_steps.append(s[:160])
    steps_s = json.dumps(clean_steps, ensure_ascii=False)
    now = _now_iso()
    with _lock:
        conn = _ensure_ready()
        row = conn.execute(
            "SELECT id, steps_json, success_count, fail_count FROM workflow_patterns "
            "WHERE goal_norm=? AND app_name=? LIMIT 1",
            (norm, clean_app),
        ).fetchone()
        if row is not None:
            sc = int(row["success_count"] or 0) + (1 if ok else 0)
            fc = int(row["fail_count"] or 0) + (0 if ok else 1)
            next_steps = steps_s if clean_steps else (row["steps_json"] or "[]")
            conn.execute(
                "UPDATE workflow_patterns SET intent=?, steps_json=?, success_count=?, fail_count=?, last_verified_at=? WHERE id=?",
                (str(intent or "act")[:24], next_steps, sc, fc, now, row["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO workflow_patterns(goal_norm, app_name, intent, steps_json, success_count, fail_count, last_verified_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (norm, clean_app, str(intent or "act")[:24], steps_s, 1 if ok else 0, 0 if ok else 1, now),
            )
        conn.commit()


def recall_workflow_patterns(goal: str = "", *, app_name: str = "", limit: int = 4) -> list[dict[str, Any]]:
    """Recall verified reusable semantic workflows (must still be verified against live UI before reuse)."""
    norm = " ".join(str(goal or "").strip().lower().split())
    clean_app = str(app_name or "").strip().lower()
    cap = max(1, int(limit or 4))
    with _lock:
        conn = _ensure_ready()
        rows = conn.execute(
            "SELECT goal_norm, app_name, intent, steps_json, success_count, fail_count, last_verified_at "
            "FROM workflow_patterns WHERE success_count > 0 ORDER BY (success_count - fail_count) DESC, id DESC LIMIT 40"
        ).fetchall()
    q_words = set(w for w in re.findall(r"[^\W_]+", norm, flags=re.UNICODE) if len(w) >= 2)
    scored: list[tuple[float, dict[str, Any]]] = []
    for r in rows:
        g = str(r["goal_norm"] or "")
        a = str(r["app_name"] or "")
        score = float(int(r["success_count"] or 0) - int(r["fail_count"] or 0))
        if clean_app and a == clean_app:
            score += 3.0
        if norm and norm in g:
            score += 5.0
        elif q_words:
            gw = set(re.findall(r"[^\W_]+", g, flags=re.UNICODE))
            overlap = len(q_words & gw)
            if overlap == 0 and (not clean_app or a != clean_app):
                continue
            score += overlap * 1.5
        scored.append((
            score,
            {
                "goal": g,
                "app_name": a,
                "intent": r["intent"],
                "steps": json.loads(r["steps_json"] or "[]"),
                "success_count": int(r["success_count"] or 0),
                "fail_count": int(r["fail_count"] or 0),
                "last_verified_at": r["last_verified_at"],
                "requires_live_ui_verification": True,
            },
        ))
    scored.sort(key=lambda x: -x[0])
    return [item for _sc, item in scored[:cap]]


def record_error_recovery(app_name: str, error_pattern: str, recovery_strategy: str, *, ok: bool = True) -> None:
    """Remember a recovery strategy that resolved an app/UI failure."""
    pat = str(error_pattern or "").strip().lower()[:140]
    strat = str(recovery_strategy or "").strip()[:240]
    if not pat or not strat:
        return
    clean_app = str(app_name or "").strip().lower()[:64]
    now = _now_iso()
    with _lock:
        conn = _ensure_ready()
        row = conn.execute(
            "SELECT id, success_count FROM error_recoveries WHERE app_name=? AND error_pattern=? AND recovery_strategy=? LIMIT 1",
            (clean_app, pat, strat),
        ).fetchone()
        if row is not None:
            sc = max(0, int(row["success_count"] or 0) + (1 if ok else -1))
            conn.execute("UPDATE error_recoveries SET success_count=?, updated_at=? WHERE id=?", (sc, now, row["id"]))
        elif ok:
            conn.execute(
                "INSERT INTO error_recoveries(app_name, error_pattern, recovery_strategy, success_count, updated_at) VALUES (?, ?, ?, 1, ?)",
                (clean_app, pat, strat, now),
            )
        conn.commit()


def recall_error_recovery(app_name: str = "", error_text: str = "", *, limit: int = 3) -> list[dict[str, Any]]:
    clean_app = str(app_name or "").strip().lower()
    err_l = str(error_text or "").strip().lower()
    cap = max(1, int(limit or 3))
    with _lock:
        conn = _ensure_ready()
        rows = conn.execute(
            "SELECT app_name, error_pattern, recovery_strategy, success_count, updated_at "
            "FROM error_recoveries WHERE success_count > 0 ORDER BY success_count DESC, id DESC LIMIT 25"
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        a = str(r["app_name"] or "")
        p = str(r["error_pattern"] or "")
        if clean_app and a and a != clean_app:
            continue
        if err_l and p and p not in err_l and a != clean_app:
            continue
        out.append({
            "app_name": a,
            "error_pattern": p,
            "recovery_strategy": r["recovery_strategy"],
            "success_count": int(r["success_count"] or 0),
        })
        if len(out) >= cap:
            break
    return out


def all_entries_for_ui() -> list[dict]:
    """Flat list for the memory panel, sorted newest first."""
    with _lock:
        conn = _ensure_ready()
        rows = conn.execute(
            "SELECT category, key, value, updated_at, importance, hits "
            "FROM facts ORDER BY updated_at DESC, id DESC"
        ).fetchall()
    return [
        {
            "category": r["category"],
            "key": r["key"],
            "value": r["value"],
            "updated": str(r["updated_at"] or "")[:10],
            "importance": int(r["importance"] or 1),
            "hits": int(r["hits"] or 0),
        }
        for r in rows
    ]


def remember(key: str, value: str, category: str = "notes", *, importance: int = 1, tags: str = "") -> str:
    target_cat = category if category in VALID_CATEGORIES else "notes"
    update_memory({target_cat: {key: {"value": value, "importance": importance, "tags": tags}}})
    return f"Remembered: {target_cat}/{key} = {value}"


def forget(key: str, category: str = "notes") -> str:
    with _lock:
        conn = _ensure_ready()
        cur = conn.execute("DELETE FROM facts WHERE category=? AND key=?", (category, key))
        conn.commit()
        if cur.rowcount > 0:
            _sync_json_snapshot(conn)
            return f"Forgotten: {category}/{key}"
        return f"Not found: {category}/{key}"


forget_memory = forget


def save_session_summary(summary: str, language: str = "") -> None:
    """Append a 1-2 sentence session summary to SQLite sessions & mirror JSON."""
    summary = (summary or "").strip()
    if not summary:
        return
    with _lock:
        conn = _ensure_ready()
        d = _today_str()
        conn.execute(
            "INSERT INTO sessions(date, summary, language, created_at) VALUES (?, ?, ?, ?)",
            (d, summary[:280], (language or "")[:40], _now_iso()),
        )
        conn.execute(
            "DELETE FROM sessions WHERE id NOT IN "
            "(SELECT id FROM sessions ORDER BY id DESC LIMIT ?)",
            (_SESSION_MAX,),
        )
        conn.commit()
        _sync_json_snapshot(conn)
        print(f"[Memory] 📝 Session saved ({d}): {summary[:60]}…")


def pop_last_session() -> dict | None:
    """Return AND remove the most recent session entry."""
    with _lock:
        conn = _ensure_ready()
        try:
            row = conn.execute(
                "SELECT id, date, summary, language FROM sessions ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM sessions WHERE id=?", (row["id"],))
            conn.commit()
            _sync_json_snapshot(conn)
            entry = {"date": row["date"], "summary": row["summary"]}
            if row["language"]:
                entry["language"] = row["language"]
            return entry
        except Exception as e:
            print(f"[Memory] ⚠️ pop_last_session error: {e}")
            return None
