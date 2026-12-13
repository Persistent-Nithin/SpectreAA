"""
Local SQLite knowledge base for SpectreAA.

Stores past investigation outcomes and retrieves similar incidents
to give the LLM context before diagnosing a new failure.
"""

import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Optional

_DB_PATH = os.getenv("SPECTRE_KB_PATH", "spectre_kb.db")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS incidents (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            process_name TEXT NOT NULL,
            issue_type  TEXT NOT NULL,
            diagnosis   TEXT NOT NULL,
            recommended_action TEXT NOT NULL,
            bot_name    TEXT NOT NULL,
            confidence  TEXT NOT NULL,
            error_summary TEXT NOT NULL,
            created_at  TEXT NOT NULL
        )
    """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_process ON incidents(process_name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_issue   ON incidents(issue_type)")
    conn.commit()


def save_fix(
    process_name: str,
    issue_type: str,
    diagnosis: str,
    fix_summary: str,
    pr_url: str,
) -> None:
    save_incident(
        process_name=process_name,
        issue_type=issue_type,
        diagnosis=diagnosis,
        recommended_action=fix_summary,
        bot_name="",
        confidence="High",
        error_summary=f"PR: {pr_url}",
    )


def save_incident(
    process_name: str,
    issue_type: str,
    diagnosis: str,
    recommended_action: str,
    bot_name: str,
    confidence: str,
    error_summary: str,
) -> None:
    with _connect() as conn:
        _ensure_table(conn)
        conn.execute(
            """INSERT INTO incidents
               (process_name, issue_type, diagnosis, recommended_action,
                bot_name, confidence, error_summary, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                process_name,
                issue_type,
                diagnosis,
                recommended_action,
                bot_name,
                confidence,
                error_summary[:500],
                datetime.now(tz=timezone.utc).isoformat(),
            ),
        )


def search_similar(process_name: str, issue_type: str = "", limit: int = 1) -> str:
    """
    Return a formatted string of past incidents for the same process or issue type.
    Returns "" if nothing found.
    """
    with _connect() as conn:
        _ensure_table(conn)
        rows = conn.execute(
            """SELECT process_name, issue_type, diagnosis, recommended_action, confidence
               FROM incidents
               WHERE process_name = ? OR issue_type = ?
               ORDER BY id DESC
               LIMIT ?""",
            (process_name, issue_type or "____", limit),
        ).fetchall()

    if not rows:
        return ""

    parts = []
    for r in rows:
        parts.append(
            f"- Process: {r['process_name']} | Issue: {r['issue_type']} | "
            f"Confidence: {r['confidence']}\n"
            f"  Diagnosis: {r['diagnosis']}\n"
            f"  Fix: {r['recommended_action']}"
        )
    return "Similar past incidents from knowledge base:\n" + "\n".join(parts)
