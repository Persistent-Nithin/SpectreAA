"""
Automation Anywhere Control Room client.

Flow:
  1. POST /v3/activity/list?historical=true  — list executions by process name + time window
  2. POST /v1/customautomation/logs          — fetch log lines for each executionId
"""

import os
from datetime import datetime, timedelta, timezone

import httpx

try:
    from .logger import get_logger
except ImportError:
    from logger import get_logger

log = get_logger("spectre_aa.aa_client")

_BASE_URL = os.getenv("AA_BASE_URL", "").rstrip("/")
_USERNAME = os.getenv("AA_USERNAME", "")
_PASSWORD = os.getenv("AA_PASSWORD", "")

_TOKEN_CACHE: dict = {}


async def _get_token() -> str:
    now = datetime.now(tz=timezone.utc)
    if _TOKEN_CACHE.get("token") and _TOKEN_CACHE.get("expires_at", now) > now:
        return _TOKEN_CACHE["token"]

    if not _BASE_URL or not _USERNAME or not _PASSWORD:
        raise RuntimeError(
            "AA credentials not set. Define AA_BASE_URL, AA_USERNAME, AA_PASSWORD in .env"
        )

    url = f"{_BASE_URL}/v2/authentication"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            url, json={"username": _USERNAME, "password": _PASSWORD}
        )
        resp.raise_for_status()
        data = resp.json()

    token = data["token"]
    ttl = int(data.get("ttlSeconds") or 0)
    cache_seconds = (ttl - 60) if ttl > 60 else 1080
    _TOKEN_CACHE["token"] = token
    _TOKEN_CACHE["expires_at"] = now + timedelta(seconds=cache_seconds)
    log.info("AA auth token obtained")
    return token


def _headers(token: str) -> dict:
    return {"X-Authorization": token, "Content-Type": "application/json"}


async def fetch_executions(
    process_name: str,
    error_time: str,
    lookback_hours: int = 0,
    lookahead_hours: int = 24,
) -> list[dict]:
    """
    List historical executions for a process around the error time.

    Searches from (error_time - lookback_hours) to (error_time + lookahead_hours).
    Returns raw activity records (each has an executionId field).
    """
    token = await _get_token()

    # Parse error_time — accept ISO string with or without Z/offset
    try:
        if error_time.endswith("Z"):
            error_dt = datetime.fromisoformat(error_time[:-1]).replace(
                tzinfo=timezone.utc
            )
        else:
            error_dt = datetime.fromisoformat(error_time)
            if error_dt.tzinfo is None:
                error_dt = error_dt.replace(tzinfo=timezone.utc)
    except (ValueError, AttributeError):
        error_dt = datetime.now(tz=timezone.utc)
        log.warning(f"Could not parse error_time={error_time!r}, defaulting to now")

    window_start = (error_dt - timedelta(hours=lookback_hours)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    window_end = (error_dt + timedelta(hours=lookahead_hours)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )

    payload = {
        "fields": [],
        "filter": {
            "operator": "and",
            "operands": [
                {"field": "fileName", "value": process_name, "operator": "substring"},
                {"operator": "gt", "field": "modifiedOn", "value": window_start},
                {"operator": "lt", "field": "modifiedOn", "value": window_end},
            ],
        },
        "sort": [{"field": "endDateTime", "direction": "desc"}],
        "page": {"offset": 0, "length": 100},
    }

    url = f"{_BASE_URL}/v3/activity/list"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            url,
            headers=_headers(token),
            json=payload,
            params={"historical": "true"},
        )
        resp.raise_for_status()
        data = resp.json()

    executions = data.get("list", [])
    log.info(
        f"Found {len(executions)} execution(s) for process={process_name!r} "
        f"in window [{window_start} … {window_end}]"
    )
    return executions


async def fetch_execution_logs(execution_id: str) -> list[dict]:
    """
    Fetch log entries for a given executionId via /v1/customautomation/logs.
    Returns raw log entry dicts (each has logLevel, logMessage.logContent, logCreatedTime, botName).
    """
    token = await _get_token()

    payload = {
        "fields": [],
        "filter": {
            "operator": "and",
            "operands": [
                {"field": "executionId", "value": execution_id, "operator": "substring"}
            ],
        },
        "sort": [{"field": "logCreatedTime", "direction": "desc"}],
        "page": {"offset": 0, "length": 200},
    }

    url = f"{_BASE_URL}/v1/customautomation/logs"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, headers=_headers(token), json=payload)
        if resp.status_code in (404, 400):
            log.warning(
                f"No logs for executionId={execution_id}: HTTP {resp.status_code}"
            )
            return []
        resp.raise_for_status()
        data = resp.json()

    entries = data.get("list", [])
    log.info(f"Fetched {len(entries)} log entry/entries for executionId={execution_id}")
    return entries


def _log_content(entry: dict) -> str:
    """Extract the log message string from a log entry."""
    msg = entry.get("logMessage", "")
    if isinstance(msg, dict):
        return msg.get("logContent", "")
    return str(msg)


async def fetch_error_logs(
    process_filter: str,
    error_time: str,
    lookback_hours: int = 0,
    lookahead_hours: int = 24,
) -> tuple[list[dict], str]:
    """
    Full pipeline: list executions → loop each → collect ERROR-level log entries.

    Returns:
        (error_entries, summary_text)
        - error_entries: list of raw log entries with logLevel == ERROR
        - summary_text: human-readable string of all error lines, or "" if none found
    """
    executions = await fetch_executions(
        process_name=process_filter,
        error_time=error_time,
        lookback_hours=lookback_hours,
        lookahead_hours=lookahead_hours,
    )

    if not executions:
        log.info("No executions found in time window")
        return [], ""

    # Pick only the first FAILED/ERROR execution after error_time
    failed_statuses = {"FAILED", "ERROR", "RUN_FAILED"}
    failed_execution = None
    for execution in executions:
        status = execution.get("status", "").upper()
        if status in failed_statuses:
            failed_execution = execution
            break

    if not failed_execution:
        # Fallback: use first execution regardless of status
        failed_execution = executions[0]
        log.info("No FAILED execution found — using first execution in window")

    exec_id = failed_execution["id"]
    entries = await fetch_execution_logs(exec_id)
    errors = [e for e in entries if e.get("logLevel", "").upper() == "ERROR"]

    if not errors:
        log.info(f"executionId={exec_id}: no ERROR logs found")
        return [], ""

    log.info(f"executionId={exec_id}: {len(errors)} ERROR log(s)")

    lines = []
    for e in errors:
        ts = e.get("logCreatedTime", "")
        bot = e.get("botName", "")
        content = _log_content(e)
        lines.append(f"[{ts}] {bot} ERROR: {content}")

    return errors, "\n".join(lines)


async def fetch_failed_jobs(
    process_filter: str = "",
    error_time: str = "",
    lookback_hours: int = 1,
    lookahead_hours: int = 24,
) -> list[dict]:
    """Kept for agent.py compatibility. Returns executions with FAILED/ERROR status."""
    executions = await fetch_executions(
        process_name=process_filter,
        error_time=error_time or datetime.now(tz=timezone.utc).isoformat(),
        lookback_hours=lookback_hours,
        lookahead_hours=lookahead_hours,
    )
    failed = [
        e
        for e in executions
        if str(e.get("status", "")).upper() in {"FAILED", "FAIL", "ERROR"}
        or e.get("error", {}).get("message", "").strip()
    ]
    log.info(f"{len(failed)} of {len(executions)} execution(s) are FAILED/ERROR")
    return failed


async def fetch_job_logs(execution_id: str) -> str:
    """Kept for agent.py compatibility. Returns ERROR log lines as a single string."""
    entries = await fetch_execution_logs(execution_id)
    errors = [e for e in entries if e.get("logLevel", "").upper() == "ERROR"]
    if not errors:
        errors = entries  # fall back to all logs if no errors
    lines = [f"[{e.get('logCreatedTime','')}] {_log_content(e)}" for e in errors]
    return "\n".join(lines)
