"""
LLM module for SpectreCodingAgent — uses Mantle (Bedrock-backed, OpenAI-compatible).
Two calls:
  1. select_target_files — pick which .bot file(s) are likely responsible
  2. analyse_and_fix     — read candidate files and produce a surgical fix

Node extraction: instead of sending the full bot file (can be 75KB+), we extract
only the nodes relevant to the diagnosis and send those (~1-2KB).
"""

import json
import re

try:
    from .mantle_client import MantleClient
except ImportError:
    from mantle_client import MantleClient

_client = MantleClient()

# Max chars of extracted nodes to send — far smaller than full file
_NODE_EXTRACT_CHAR_LIMIT = 4_000
_MAX_RETRIES = 2


def _parse(raw: str) -> dict:
    cleaned = (
        raw.strip()
        .removeprefix("```json")
        .removeprefix("```")
        .removesuffix("```")
        .strip()
    )
    return json.loads(cleaned)


def _extract_relevant_nodes(bot_content: str, diagnosis: str) -> tuple[list[dict], list[dict]]:
    """
    Parse the bot JSON and extract nodes relevant to the diagnosis.
    Returns (relevant_nodes, all_nodes_flat) so the caller can reference uids.
    Relevant = node whose attributes contain keywords from the diagnosis.
    """
    try:
        bot_json = json.loads(bot_content)
    except json.JSONDecodeError:
        return [], []

    # Pull keywords from diagnosis — variable names, error phrases
    keywords = set()
    for word in re.findall(r'\$[\w\[\]]+\$|[A-Z][a-z]+(?:[A-Z][a-z]+)+|\b\w{4,}\b', diagnosis):
        keywords.add(word.lower())
    # Always include list-access patterns
    keywords.update(["list", "index", "bound", "capture", "username", "login"])

    all_nodes: list[dict] = []
    relevant: list[dict] = []

    def _walk(nodes: list, parent_uid: str = ""):
        for node in nodes:
            flat = {
                "uid": node.get("uid", ""),
                "commandName": node.get("commandName", ""),
                "packageName": node.get("packageName", ""),
                "attributes": node.get("attributes", []),
                "parent_uid": parent_uid,
            }
            all_nodes.append(flat)

            # Check if any attribute value contains a keyword
            node_str = json.dumps(node).lower()
            if any(kw in node_str for kw in keywords):
                relevant.append(node)

            if node.get("children"):
                _walk(node["children"], node.get("uid", ""))

    _walk(bot_json.get("nodes", []))
    return relevant, all_nodes


def _validate_fix(fix_entry: dict) -> str:
    """
    Validate a single fix entry. Returns "" if valid, error message if not.
    Checks: fixed_node is valid JSON dict, target_node_uid is non-empty for node_replace.
    """
    patch_mode = fix_entry.get("patch_mode", "")

    if patch_mode == "node_replace":
        uid = fix_entry.get("target_node_uid", "")
        if not uid:
            return "target_node_uid is empty"
        fixed_node = fix_entry.get("fixed_node")
        if not isinstance(fixed_node, dict):
            return "fixed_node is not a JSON object"
        if not fixed_node:
            return "fixed_node is empty"
        # Must have uid to be re-insertable
        if "uid" not in fixed_node:
            return "fixed_node missing 'uid' field"

    elif patch_mode == "full_rewrite":
        rewritten = fix_entry.get("rewritten_bot", "")
        if not rewritten:
            return "rewritten_bot is empty"
        try:
            json.loads(rewritten)
        except json.JSONDecodeError as e:
            return f"rewritten_bot is not valid JSON: {e}"

    return ""


async def select_target_files(diagnosis: str, repo_summary: str) -> dict:
    prompt = f"""You are an Automation Anywhere (A360) expert. A bot has failed and you need to identify which .bot file(s) contain the root cause.

=== DIAGNOSIS ===
{diagnosis}

=== REPOSITORY STRUCTURE ===
{repo_summary}

=== INSTRUCTIONS ===
1. Read the diagnosis carefully — look for command names, variable names, error messages, or action types.
2. Identify ALL .bot files that are likely involved in the failure.
3. Return only files that are genuinely relevant — cap at 5 maximum.
4. If you cannot determine the file with any confidence, return an empty candidates list.

Respond ONLY in valid JSON:
{{
  "candidates": ["relative/path/to/file.bot"],
  "reason": "one sentence explaining why these files were selected",
  "confidence": "High|Medium|Low"
}}"""

    response = _client.call(
        system="You are an Automation Anywhere A360 expert. Always respond with valid JSON only.",
        user=prompt,
    )
    return _parse(response)


async def analyse_and_fix(
    diagnosis: str,
    recommended_action: str,
    candidate_files: dict,
    prior_fix: str = "",
) -> dict:
    # Build extracted-nodes section instead of raw file content
    files_section = ""
    for path, content in candidate_files.items():
        relevant_nodes, all_nodes = _extract_relevant_nodes(content, diagnosis)

        if relevant_nodes:
            nodes_json = json.dumps(relevant_nodes, indent=2)
            if len(nodes_json) > _NODE_EXTRACT_CHAR_LIMIT:
                nodes_json = nodes_json[:_NODE_EXTRACT_CHAR_LIMIT] + "\n... [truncated]"
            files_section += f"\n=== FILE: {path} (relevant nodes only) ===\n{nodes_json}\n"
        else:
            # Fallback: send first 3000 chars of file if extraction found nothing
            files_section += f"\n=== FILE: {path} (first 3000 chars) ===\n{content[:3000]}\n"

    prior_fix_section = ""
    if prior_fix:
        prior_fix_section = f"\n=== PRIOR FIX FROM KNOWLEDGE BASE ===\n{prior_fix[:1000]}\n"

    prompt = _build_prompt(diagnosis, recommended_action, files_section, prior_fix_section)

    for attempt in range(_MAX_RETRIES):
        response = _client.call(
            system="You are an Automation Anywhere A360 expert. Always respond with valid JSON only.",
            user=prompt,
        )
        try:
            result = _parse(response)
        except json.JSONDecodeError as e:
            if attempt < _MAX_RETRIES - 1:
                # Retry with the broken response so the LLM can self-correct
                prompt = (
                    f"Your previous response was not valid JSON. Error: {e}\n\n"
                    f"Previous response (broken):\n{response[:2000]}\n\n"
                    f"Rewrite it as valid JSON only, following the same schema."
                )
                continue
            raise

        # Validate each fix entry
        fixes = result.get("fixes", [])
        validation_errors = []
        for fix_entry in fixes:
            err = _validate_fix(fix_entry)
            if err:
                validation_errors.append(f"{fix_entry.get('target_file', '?')}: {err}")

        if validation_errors and attempt < _MAX_RETRIES - 1:
            error_list = "\n".join(validation_errors)
            prompt = (
                f"Your fix response had validation errors:\n{error_list}\n\n"
                f"Previous response:\n{response[:3000]}\n\n"
                f"Fix the issues and return the corrected JSON only."
            )
            continue

        return result

    # Should not reach here
    return {"can_fix": False, "fixes": [], "explanation": "LLM failed after retries", "confidence": "Low", "caveats": []}


def _build_prompt(diagnosis: str, recommended_action: str, files_section: str, prior_fix_section: str) -> str:
    return f"""You are an expert Automation Anywhere (A360) developer. A bot has failed and SpectreAI has diagnosed the issue.
Your job: analyse the relevant .bot nodes (JSON format) and produce the minimal fix.

=== DIAGNOSIS ===
{diagnosis}

=== RECOMMENDED ACTION ===
{recommended_action}{prior_fix_section}

=== RELEVANT BOT NODES ==={files_section}

=== AA BOT FILE FORMAT ===
- .bot files are JSON with "nodes": array of command objects
- Each node has "uid", "commandName", "packageName", "attributes", "children"
- Each attribute has "name" and "value" (with "type" and actual value field)
- List variables: "$variableName[index]$" where index is 1-based
- For node_replace: provide the COMPLETE corrected node including its uid

=== INSTRUCTIONS ===
1. Identify the specific node(s) causing the failure by matching diagnosis to commandName and attribute values.
2. For node_replace: "fixed_node" MUST be a complete JSON object with "uid" matching "target_node_uid".
3. Set can_fix = false for: credential rotation, infra changes, data issues, unclear root cause.
4. issue_type_label: "<App> - <Failure Type>" e.g. "OrangeHRM - List Index Out of Bounds"
5. failure_category: list-bounds / credential / data / api / config / exception-handling / selector / unknown

Respond ONLY in valid JSON:
{{
  "can_fix": true,
  "fixes": [
    {{
      "target_file": "relative/path.bot",
      "target_activity": "description of the activity being fixed",
      "patch_mode": "node_replace|full_rewrite",
      "target_node_uid": "",
      "fixed_node": {{}},
      "rewritten_bot": "",
      "commit_message": ""
    }}
  ],
  "explanation": "",
  "confidence": "High|Medium|Low",
  "issue_type_label": "<App> - <Failure Type>",
  "failure_category": "list-bounds|credential|data|api|config|exception-handling|selector|unknown",
  "caveats": []
}}"""
