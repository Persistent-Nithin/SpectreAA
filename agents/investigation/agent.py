"""
SpectreAA Investigation Agent.

Flow:
  1. Fetch AA executions in a time window around the reported error_time
  2. Loop each execution, collect ERROR-level log entries
  3. If no errors found → return error_found=False (skip coding agent)
  4. Send error logs to Mantle LLM for diagnosis
  5. Return structured InvestigateOut
"""

import asyncio
import logging

from pydantic import BaseModel

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

try:
    from .aa_client import fetch_error_logs
    from .kb import save_incident, search_similar
    from .llm import diagnose_from_logs
    from .logger import get_logger
except ImportError:
    from aa_client import fetch_error_logs
    from kb import save_incident, search_similar
    from llm import diagnose_from_logs
    from logger import get_logger

log = get_logger("spectre.agent")


class InvestigateIn(BaseModel):
    process_name: str
    description: str
    team: str
    error_time: str
    channel_id: str = ""
    thread_ts: str = ""


class InvestigateOut(BaseModel):
    diagnosis: str
    bot_name: str
    confidence: str
    error_found: bool
    recommended_action: str
    issue_type: str = "unknown"


async def investigate(input: InvestigateIn) -> InvestigateOut:
    return await _run(input)


async def _run(input: InvestigateIn) -> InvestigateOut:
    log.info(
        "Starting investigation — process=%s error_time=%s team=%s",
        input.process_name,
        input.error_time,
        input.team,
    )

    # Step 1: Fetch ERROR-level logs from AA Control Room
    try:
        error_entries, error_summary = await fetch_error_logs(
            process_filter=input.process_name,
            error_time=input.error_time,
        )
    except Exception as exc:
        log.error("AA Control Room fetch failed: %s", exc)
        return InvestigateOut(
            diagnosis=f"Could not fetch AA Control Room logs: {exc}",
            bot_name="Unknown",
            confidence="Low",
            error_found=False,
            recommended_action="Check AA_BASE_URL, AA_USERNAME, AA_PASSWORD in .env and verify AA connectivity.",
        )

    # Step 2: If no ERROR logs found, nothing to fix
    if not error_summary:
        log.info("No ERROR-level logs found — skipping coding agent")
        return InvestigateOut(
            diagnosis=(
                f"No ERROR-level log entries found for process '{input.process_name}' "
                f"in the time window around {input.error_time}. "
                f"The executions may have completed successfully or the window may need widening."
            ),
            bot_name="Unknown",
            confidence="Low",
            error_found=False,
            recommended_action=(
                "Try widening the search window (--hours flag) or verify the process name matches "
                "the fileName field in AA Control Room."
            ),
        )

    log.info("Found %d ERROR log entry/entries — sending to LLM", len(error_entries))

    # Step 3: Search local KB for similar past incidents
    past_incidents = search_similar(process_name=input.process_name)
    if past_incidents:
        log.info("KB: found similar past incidents")
    else:
        log.info("KB: no past incidents found")

    # Step 4: LLM diagnosis
    result = await diagnose_from_logs(
        process_name=input.process_name,
        error_log_summary=error_summary,
        team=input.team,
        past_incidents=past_incidents,
    )

    out = InvestigateOut(
        diagnosis=result.get("diagnosis", "Unable to diagnose"),
        bot_name=result.get("bot_name", "Unknown"),
        confidence=result.get("confidence", "Low"),
        error_found=result.get("error_found", False),
        recommended_action=result.get("recommended_action", ""),
        issue_type=result.get("issue_type", "unknown"),
    )

    # Step 5: Save to local KB if error was found
    if out.error_found:
        try:
            save_incident(
                process_name=input.process_name,
                issue_type=out.issue_type,
                diagnosis=out.diagnosis,
                recommended_action=out.recommended_action,
                bot_name=out.bot_name,
                confidence=out.confidence,
                error_summary=error_summary,
            )
            log.info("KB: incident saved")
        except Exception as exc:
            log.warning("KB save failed: %s", exc)

    log.info(
        "Investigation complete — error_found=%s confidence=%s bot=%s issue_type=%s",
        out.error_found,
        out.confidence,
        out.bot_name,
        out.issue_type,
    )
    return out


if __name__ == "__main__":
    result = asyncio.run(
        investigate(
            InvestigateIn(
                process_name="101_SpectreAI_AA_Bot",
                description="",
                team="RPA",
                error_time="2026-12-13T09:16:00Z",  # 14:46 IST = 09:16 UTC, 0hr lookback + 24hr lookahead
            )
        )
    )
    print(result)
