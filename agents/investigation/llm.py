"""
LLM diagnosis for SpectreAA investigation agent.

Single call: given AA error logs, return a structured diagnosis JSON.
"""

import json
import logging

try:
    from .mantle_client import call, strip_llm_wrapper
except ImportError:
    from mantle_client import call, strip_llm_wrapper

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = """\
You are SpectreAI, an expert RPA failure analyst for Automation Anywhere bots.

Given error logs from an AA Control Room execution, you must:
1. Identify the root cause of the failure
2. Determine which bot/step failed
3. Recommend a concrete fix

Respond ONLY with valid JSON in this exact shape:
{
  "error_found": true,
  "bot_name": "<name of the bot that failed>",
  "diagnosis": "<clear 1-3 sentence root cause explanation>",
  "recommended_action": "<specific fix or next step>",
  "confidence": "High" | "Medium" | "Low",
  "issue_type": "ui_element" | "credential" | "network" | "data" | "permission" | "logic" | "unknown"
}

If the logs contain no actionable error, set error_found to false and explain briefly in diagnosis.
"""


async def diagnose_from_logs(
    process_name: str,
    error_log_summary: str,
    team: str = "RPA",
    past_incidents: str = "",
) -> dict:
    """
    Call Mantle LLM with AA error logs and return a parsed diagnosis dict.
    Falls back to a low-confidence default on any failure.
    """
    kb_section = f"\n{past_incidents}\n" if past_incidents else ""
    user_msg = f"""\
Process: {process_name}
Team: {team}
{kb_section}
AA Control Room error logs:
{error_log_summary}
"""

    try:
        raw = call(system=_SYSTEM_PROMPT, user=user_msg)
        cleaned = strip_llm_wrapper(raw)
        result = json.loads(cleaned)
        result["confidence"] = result.get("confidence", "Low").capitalize()
        logger.info(
            "LLM diagnosis: error_found=%s confidence=%s issue_type=%s",
            result.get("error_found"),
            result.get("confidence"),
            result.get("issue_type"),
        )
        return result
    except Exception as exc:
        logger.error("LLM diagnosis failed: %s", exc)
        return {
            "error_found": False,
            "bot_name": "Unknown",
            "diagnosis": f"LLM diagnosis failed: {exc}",
            "recommended_action": "Review the AA Control Room logs manually.",
            "confidence": "Low",
            "issue_type": "unknown",
        }
