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


def _extract_relevant_nodes(bot_content: str, diagnosis: str, failure_category: str = "") -> tuple[list[dict], list[dict]]:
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

    is_selector_failure = failure_category == "selector"
    all_nodes: list[dict] = []
    relevant: list[dict] = []

    def _strip_blobs(attributes: list, is_selector_failure: bool) -> list:
        """Strip uiObject blob for logic failures; for selector failures keep key selector fields."""
        result = []
        for attr in attributes:
            val = attr.get("value", {})
            if isinstance(val, dict) and "uiObject" in val:
                ui = val.get("uiObject", {})
                if is_selector_failure:
                    # Decode blob and keep only the selector-relevant parts
                    import base64
                    blob_str = ui.get("blob", "")
                    try:
                        blob_data = json.loads(base64.b64decode(blob_str + "==").decode("utf-8"))
                        props = blob_data.get("objNode", {}).get("properties", [])
                        selector_keys = {"DOMXPath", "CSS Selector", "HTML Name", "HTML ID", "Name", "Role"}
                        selector_props = [p for p in props if p.get("name") in selector_keys and p.get("value")]
                        criteria = ui.get("criteria", {})
                        readable_ui = {
                            "controlType": ui.get("controlType", ""),
                            "selector_properties": selector_props,
                            "active_criteria": {k: v for k, v in criteria.items() if "True" in str(v)},
                        }
                    except Exception:
                        readable_ui = {"blob": "<decode error>", "controlType": ui.get("controlType", "")}
                    stripped_val = {k: v for k, v in val.items() if k != "uiObject"}
                    stripped_val["uiObject"] = readable_ui
                else:
                    stripped_val = {k: v for k, v in val.items() if k != "uiObject"}
                    stripped_val["uiObject"] = {"blob": "<truncated>", "controlType": ui.get("controlType", "")}
                result.append({**attr, "value": stripped_val})
            else:
                result.append(attr)
        return result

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
                stripped_node = {**node, "attributes": _strip_blobs(node.get("attributes", []), is_selector_failure)}
                relevant.append(stripped_node)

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

    elif patch_mode == "tree_op":
        if not fix_entry.get("operation"):
            return "tree_op missing operation"
        if not fix_entry.get("target_node_uid"):
            return "tree_op missing target_node_uid"
        if not isinstance(fix_entry.get("parent_node"), dict):
            return "tree_op missing parent_node"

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


def _extract_variable_map(nodes: list) -> dict:
    """
    Scan all attribute values in the given nodes for AA variable expressions.
    Returns a dict: bare_name -> list of full expressions seen.
    e.g. {"$vlsUserNAme$": ["$vlsUserNAme[1]$", "$vlsUserNAme[2]$"]}
    This is injected into the prompt so the LLM cannot invent placeholder names.
    """
    var_map: dict[str, list[str]] = {}
    pattern = re.compile(r'\$[\w]+(?:\[\d+\])?\$')

    def _scan_value(v):
        if isinstance(v, str):
            for m in pattern.findall(v):
                bare = re.sub(r'\[\d+\]', '', m)
                var_map.setdefault(bare, [])
                if m not in var_map[bare]:
                    var_map[bare].append(m)
        elif isinstance(v, dict):
            for sub in v.values():
                _scan_value(sub)
        elif isinstance(v, list):
            for item in v:
                _scan_value(item)

    for node in nodes:
        for attr in node.get("attributes", []):
            _scan_value(attr.get("value", ""))
    return var_map


async def analyse_and_fix(
    diagnosis: str,
    recommended_action: str,
    candidate_files: dict,
    prior_fix: str = "",
    failure_category: str = "",
) -> dict:
    # Build extracted-nodes section instead of raw file content
    files_section = ""
    all_relevant_nodes: list[dict] = []
    for path, content in candidate_files.items():
        relevant_nodes, all_nodes = _extract_relevant_nodes(content, diagnosis, failure_category)

        if relevant_nodes:
            nodes_json = json.dumps(relevant_nodes, indent=2)
            if len(nodes_json) > _NODE_EXTRACT_CHAR_LIMIT:
                nodes_json = nodes_json[:_NODE_EXTRACT_CHAR_LIMIT] + "\n... [truncated]"
            files_section += f"\n=== FILE: {path} (relevant nodes only) ===\n{nodes_json}\n"
            all_relevant_nodes.extend(relevant_nodes)
        else:
            # Fallback: send first 3000 chars of file if extraction found nothing
            files_section += f"\n=== FILE: {path} (first 3000 chars) ===\n{content[:3000]}\n"

    # Build variable map from all relevant nodes and inject into prompt
    var_map = _extract_variable_map(all_relevant_nodes)
    var_section = ""
    if var_map:
        lines = []
        for bare, exprs in var_map.items():
            if len(exprs) == 1 and exprs[0] == bare:
                lines.append(f"  - {bare}")
            else:
                lines.append(f"  - {bare}  (seen as: {', '.join(exprs)})")
        var_section = "\n=== VARIABLES FOUND IN NODES ===\nUse ONLY these variable names. Never invent new ones.\n" + "\n".join(lines) + "\n"

    prior_fix_section = ""
    if prior_fix:
        prior_fix_section = f"\n=== PRIOR FIX FROM KNOWLEDGE BASE ===\n{prior_fix[:1000]}\n"

    prompt = _build_prompt(diagnosis, recommended_action, files_section, prior_fix_section, var_section)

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


def _build_prompt(diagnosis: str, recommended_action: str, files_section: str, prior_fix_section: str, var_section: str = "") -> str:
    return f"""You are an expert Automation Anywhere (A360) developer. A bot has failed and SpectreAI has diagnosed the issue.
Your job: analyse the relevant .bot nodes (JSON format) and produce the minimal fix.

=== DIAGNOSIS ===
{diagnosis}

=== RECOMMENDED ACTION ===
{recommended_action}{prior_fix_section}

=== RELEVANT BOT NODES ==={files_section}{var_section}

=== AA BOT FILE FORMAT ===
- .bot files are JSON with "nodes": array of command objects
- Each node has "uid", "commandName", "packageName", "attributes", "children"
- Each attribute has "name" and "value" (with "type" and actual value field)
- List variables: "$variableName[index]$" where index is 1-based
- For node_replace: provide the COMPLETE corrected node including its uid
- For tree_op insert_parent: provide only the new wrapper node — Python moves the original node inside it

=== INSTRUCTIONS ===
1. Identify the specific node(s) causing the failure by matching diagnosis to commandName and attribute values.
2. Choose patch_mode:
   - node_replace: for attribute-level fixes (wrong value, wrong expression) — provide complete fixed_node
   - tree_op: for structural fixes (wrapping a node in an if-guard) — provide operation + parent_node only, never duplicate the original node
   - full_rewrite: last resort only
3. For tree_op insert_parent: parent_node must have a new uuid4 uid, correct commandName/packageName, attributes in AA format, and empty children array.
4. Set can_fix = false for: credential rotation, infra changes, data issues, unclear root cause.
5. issue_type_label: "<App> - <Failure Type>" e.g. "OrangeHRM - List Index Out of Bounds"
6. failure_category: list-bounds / credential / data / api / config / exception-handling / selector / unknown
7. CRITICAL: Use ONLY the variable names listed in the VARIABLES FOUND IN NODES section above. Never invent names like "yourListVariable", "myList", "listVar" etc. When guarding a list access like $someVar[1]$, the listSize check must use the bare form $someVar$ (strip the [index] suffix). The bare form is listed in VARIABLES FOUND IN NODES.

Respond ONLY in valid JSON:
{{
  "can_fix": true,
  "fixes": [
    {{
      "target_file": "relative/path.bot",
      "target_activity": "description of the activity being fixed",
      "patch_mode": "node_replace|tree_op|full_rewrite",
      "target_node_uid": "",
      "fixed_node": {{}},
      "operation": "insert_parent",
      "parent_node": {{}},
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
