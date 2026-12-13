"""
SpectreAI for Automation Anywhere
----------------------------------
Calls SpectreInvestigationAgent (which fetches AA Control Room logs internally),
then SpectreCodingAgent to open a GitHub draft PR with the fix.

Usage:
    python main.py --process "Invoice Bot" --error-time "2026-12-13T08:00:00Z"
    python main.py --process "Invoice Bot" --hours 24
"""

import argparse
import asyncio
import glob
import importlib.util
import os
import sys
import time

_DEMO_MODE = False


def _pause(secs: float = 0.5):
    if _DEMO_MODE:
        time.sleep(secs)

_BASE = os.path.dirname(__file__)


def _load_module(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load(agent_name: str, agent_dir: str, entry_file: str):
    """Load entry_file as agent_name, with agent_dir on sys.path.
    Bare module names (kb, llm, logger, etc.) are registered under agent_name.X
    so each agent's modules don't collide with the other's."""
    # Put this agent's dir at front of path for bare imports during exec
    if agent_dir in sys.path:
        sys.path.remove(agent_dir)
    sys.path.insert(0, agent_dir)

    # Collect all support modules, load dependencies first
    entry_mname = os.path.splitext(os.path.basename(entry_file))[0]
    all_fpaths = {
        os.path.splitext(os.path.basename(f))[0]: f
        for f in glob.glob(os.path.join(agent_dir, "*.py"))
        if os.path.splitext(os.path.basename(f))[0] not in ("__init__", entry_mname)
    }
    # Load leaf deps first so they're registered before anything that imports them
    _FIRST = ["logger", "mantle_client", "kb", "auth"]
    load_order = [m for m in _FIRST if m in all_fpaths] + [
        m for m in sorted(all_fpaths) if m not in _FIRST
    ]
    for mname in load_order:
        if mname not in all_fpaths:
            continue
        qualified = f"{agent_name}.{mname}"
        _load_module(qualified, all_fpaths[mname])
        sys.modules[mname] = sys.modules[qualified]

    mod = _load_module(agent_name, entry_file)

    # Remove agent dir from path so it doesn't bleed into the next agent load
    if agent_dir in sys.path:
        sys.path.remove(agent_dir)

    return mod


try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

_inv_dir = os.path.join(_BASE, "agents", "investigation")
_cod_dir = os.path.join(_BASE, "agents", "coding")

_inv = _load("inv_agent", _inv_dir, os.path.join(_inv_dir, "agent.py"))
_cod = _load("cod_agent", _cod_dir, os.path.join(_cod_dir, "agent.py"))

investigate = _inv.investigate
InvestigateIn = _inv.InvestigateIn
fix = _cod.fix
FixIn = _cod.FixIn


def _parse_ist_to_utc(date_str: str, time_str: str) -> str:
    """Parse date + time (IST) into a UTC ISO string."""
    from datetime import datetime, timezone, timedelta
    IST = timezone(timedelta(hours=5, minutes=30))

    time_str = time_str.strip().upper().replace(".", "").replace(",", "")
    # Try 12-hour formats: 2:30 PM, 2:30PM, 2 PM, 14:30
    for fmt in ("%I:%M %p", "%I:%M%p", "%I %p", "%H:%M", "%H:%M:%S"):
        try:
            t = datetime.strptime(time_str, fmt)
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"Could not parse time: {time_str!r}. Use format like '2:30 PM' or '14:30'.")

    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            d = datetime.strptime(date_str.strip(), fmt)
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"Could not parse date: {date_str!r}. Use format like '2026-12-13'.")

    ist_dt = datetime(d.year, d.month, d.day, t.hour, t.minute, t.second, tzinfo=IST)
    utc_dt = ist_dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _banner():
    print("\n" + "=" * 60)
    print("  SpectreAI  --  Autonomous Bot Failure Response")
    print("=" * 60)


def _prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"  {label}{suffix}: ").strip()
    return val or default


def _section(title: str):
    _pause(1.0)
    print(f"\n{'-' * 60}")
    print(f"  {title}")
    print(f"{'-' * 60}")


def _say(msg: str, pause: float = 0.5):
    print(f"  {msg}")
    _pause(pause)


async def run(process_name: str, error_time: str, team: str = "RPA", description: str = ""):
    _section("SpectreInvestigationAgent")
    _say("Connecting to Automation Anywhere Control Room...")
    _say(f"Looking up failed executions for: {process_name}")
    _say(f"Time window starting: {error_time}")
    _say("Fetching error logs and sending to diagnosis agent...", pause=1.0)

    investigation = await investigate(
        InvestigateIn(
            process_name=process_name,
            description=description,
            team=team,
            error_time=error_time,
        )
    )

    if not investigation.error_found:
        _say("No actionable error found in the given time window.")
        _say("Recommendation: widen the time window or verify the process name.")
        return

    _say(f"Bot identified: {investigation.bot_name}")
    _say(f"Confidence: {investigation.confidence}")
    _say("")
    _say(f"Diagnosis:")
    _say(f"  {investigation.diagnosis}")
    _say("")
    _say(f"Recommended fix:")
    _say(f"  {investigation.recommended_action}")

    _section("SpectreCodingAgent")
    _say("Locating source repository on GitHub...")
    _say("Reading bot file and extracting relevant nodes...")
    _say("Sending to AI for fix analysis...", pause=1.0)

    fix_result = await fix(
        FixIn(
            process_name=process_name,
            diagnosis=investigation.diagnosis,
            recommended_action=investigation.recommended_action,
            confidence=investigation.confidence,
            issue_type=investigation.issue_type,
        )
    )

    _section("Result")
    _pause(1.5)
    if fix_result.is_duplicate:
        _say(f"Duplicate detected — an existing PR already covers this issue.")
        _say(f"Existing PR: {fix_result.pr_url}")
        return

    if fix_result.fixed:
        _say(f"Fix applied successfully to: {', '.join(fix_result.files_changed)}")
        _say(f"Fix summary: {fix_result.fix_description}")
    else:
        _say("Could not apply an automated fix — a diagnosis report has been created.")
        _say(f"Reason: {fix_result.fix_description}")

    _say("")
    _say(f"Pull Request: {fix_result.pr_url}")
    print("\n" + "=" * 60 + "\n")


def main():
    parser = argparse.ArgumentParser(description="SpectreAI for Automation Anywhere")
    parser.add_argument("--process", default="", help="Bot/process name")
    parser.add_argument("--error-time", default="", help="ISO timestamp of the failure")
    parser.add_argument("--hours", type=int, default=0, help="Look back N hours from now")
    parser.add_argument("--team", default="", help="Team name")
    parser.add_argument("--demo", action="store_true", help="Demo mode: suppress internal logs")
    args = parser.parse_args()

    if args.demo:
        import logging
        logging.disable(logging.INFO)
        global _DEMO_MODE
        _DEMO_MODE = True

    # Interactive mode if no args provided
    process_name = args.process
    error_time = args.error_time
    team = args.team

    description = ""
    if not process_name:
        _banner()
        _say("Please provide the details of the failed bot run.\n")
        process_name = _prompt("Bot / Process name")
        description = _prompt("Issue description (what went wrong)")
        date_str = _prompt("Date of failure (e.g. 2026-12-13)")
        time_str = _prompt("Time of failure IST (e.g. 2:30 PM or 14:30)")
        team = _prompt("Team", default="RPA")
        error_time = _parse_ist_to_utc(date_str, time_str)
        print()

    if not error_time and args.hours:
        from datetime import datetime, timedelta, timezone
        error_time = (
            datetime.now(tz=timezone.utc) - timedelta(hours=args.hours)
        ).isoformat()

    if not team:
        team = "RPA"

    asyncio.run(run(process_name=process_name, error_time=error_time, team=team, description=description))


if __name__ == "__main__":
    main()
