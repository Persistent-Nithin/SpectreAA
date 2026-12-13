"""
SpectreCodingAgent — orchestrates the full fix flow.

1. Find GitHub repo by process name topic
2. Check for duplicate PRs/issues
3. Fetch all .bot files via GitHub API (no clone)
4. LLM call 1: select candidate files from repo summary
5. LLM call 2: analyse candidates and produce surgical fix
6. Apply patches (one per file) and commit via API
7. Open DRAFT PR with labels + assignee
"""

import asyncio
import json
import os
import re

from pydantic import BaseModel

try:
    from .github_client import (_commit_report, check_duplicate,
                                commit_file_to_branch, create_draft_pr,
                                ensure_branch, fetch_bot_contents,
                                fetch_bot_listing, find_repo_by_process,
                                get_codeowner, get_last_committer)
    from .kb import save_fix, search_similar
    from .llm import analyse_and_fix, select_target_files
    from .logger import get_logger
except ImportError:
    from github_client import (_commit_report, check_duplicate,
                               commit_file_to_branch, create_draft_pr,
                               ensure_branch, fetch_bot_contents,
                               fetch_bot_listing, find_repo_by_process,
                               get_codeowner, get_last_committer)
    from kb import save_fix, search_similar
    from llm import analyse_and_fix, select_target_files
    from logger import get_logger


def _build_repo_summary(bot_files: list[dict]) -> str:
    """Build a simple repo summary from .bot file listing."""
    if not bot_files:
        return "No .bot files found in repository."
    lines = [f"Repository contains {len(bot_files)} bot file(s):"]
    for f in bot_files:
        lines.append(f"  - {f['path']} ({f['size']} bytes)")
    return "\n".join(lines)

log = get_logger("spectre.coding_agent")

_SUPPORT_HANDLE_FALLBACK = os.getenv("SPECTRE_SUPPORT_HANDLE", "the automation team")


class FixIn(BaseModel):
    process_name: str
    diagnosis: str
    recommended_action: str
    confidence: str = "Medium"
    issue_type: str = ""


class FixOut(BaseModel):
    fixed: bool
    pr_url: str
    repo_full_name: str
    branch_name: str
    files_changed: list
    fix_description: str
    llm_confidence: str
    is_duplicate: bool
    message: str


def _replace_node_inplace(original_content: str, target_uid: str, fixed_node: dict) -> tuple[str, str]:
    """
    Replace a node in the bot JSON without reformatting the whole file.
    AA .bot files are minified (single line), so we serialize both the original
    and fixed node as compact JSON and do a string replacement.
    Returns (patched_content, error_message). error_message is "" on success.
    """
    try:
        orig_json = json.loads(original_content)
    except json.JSONDecodeError as e:
        return "", f"bot file is not valid JSON: {e}"

    def find_node(nodes: list):
        for node in nodes:
            if node.get("uid") == target_uid:
                return node
            if node.get("children"):
                r = find_node(node["children"])
                if r:
                    return r
        return None

    orig_node = find_node(orig_json.get("nodes", []))
    if not orig_node:
        return "", f"node with uid '{target_uid}' not found in bot file"

    # Compact serialization — matches the minified file format
    orig_node_str = json.dumps(orig_node, separators=(",", ":"))
    fixed_node_str = json.dumps(fixed_node, separators=(",", ":"))

    if orig_node_str not in original_content:
        # Key order differs between parsed JSON and raw file — find the node's
        # exact substring by scanning for its uid and extracting the full object span
        uid_marker = f'"uid":"{target_uid}"'
        pos = original_content.find(uid_marker)
        if pos == -1:
            uid_marker_space = f'"uid": "{target_uid}"'
            pos = original_content.find(uid_marker_space)
        if pos != -1:
            # Walk back to find the opening { of this node
            depth = 0
            start = pos
            while start >= 0:
                if original_content[start] == '}':
                    depth += 1
                elif original_content[start] == '{':
                    if depth == 0:
                        break
                    depth -= 1
                start -= 1
            # Walk forward to find the closing }
            depth = 0
            end = start
            while end < len(original_content):
                if original_content[end] == '{':
                    depth += 1
                elif original_content[end] == '}':
                    depth -= 1
                    if depth == 0:
                        end += 1
                        break
                end += 1
            if start >= 0 and end > start:
                patched = original_content[:start] + fixed_node_str + original_content[end:]
                return patched, ""

        # Last resort: full reformat keeping minified style
        bot_json = json.loads(original_content)

        def replace_node(nodes: list) -> bool:
            for i, node in enumerate(nodes):
                if node.get("uid") == target_uid:
                    nodes[i] = fixed_node
                    return True
                if node.get("children") and replace_node(node["children"]):
                    return True
            return False

        replace_node(bot_json.get("nodes", []))
        return json.dumps(bot_json, separators=(",", ":")), ""

    patched = original_content.replace(orig_node_str, fixed_node_str, 1)
    return patched, ""


def _apply_tree_op(original_content: str, entry: dict) -> tuple[str, str]:
    """
    Apply a tree operation to bot JSON. Returns (patched_content, error).
    Supported operations:
      insert_parent — wrap target node inside a new parent node
    """
    import uuid as _uuid
    operation = entry.get("operation", "")
    target_uid = entry.get("target_node_uid", "")
    if not operation or not target_uid:
        return "", "tree_op missing operation or target_node_uid"

    try:
        bot_json = json.loads(original_content)
    except json.JSONDecodeError as e:
        return "", f"bot file is not valid JSON: {e}"

    if operation == "insert_parent":
        parent_node = entry.get("parent_node")
        if not parent_node or not isinstance(parent_node, dict):
            return "", "insert_parent missing parent_node"

        # Ensure parent has a real uid
        if not parent_node.get("uid") or "<" in parent_node.get("uid", ""):
            parent_node["uid"] = str(_uuid.uuid4())
        parent_node["children"] = []

        found = [False]

        def _insert(nodes: list) -> bool:
            for i, node in enumerate(nodes):
                if node.get("uid") == target_uid:
                    parent_node["children"] = [node]
                    nodes[i] = parent_node
                    found[0] = True
                    return True
                if _insert(node.get("children", [])):
                    return True
            return False

        if not _insert(bot_json.get("nodes", [])):
            return "", f"node with uid '{target_uid}' not found"

        return json.dumps(bot_json, separators=(",", ":")), ""

    return "", f"unsupported tree_op operation '{operation}'"


def _apply_fix_entry(
    entry: dict, candidate_files: dict, repo_full_name: str, branch_name: str
) -> tuple:
    """Apply a single fix entry. Returns (patched: bool, skip_reason: str)."""
    patch_mode = entry.get("patch_mode", "")
    target_file = entry.get("target_file", "")
    commit_msg = entry.get("commit_message") or "[SpectreAI] Fix"

    if patch_mode == "node_replace":
        original_content = candidate_files.get(target_file)
        if not original_content:
            return False, f"content of {target_file} not available"

        target_uid = entry.get("target_node_uid", "")
        fixed_node = entry.get("fixed_node")
        if not target_uid or not fixed_node:
            return False, "node_replace missing target_node_uid or fixed_node"

        patched_content, err = _replace_node_inplace(original_content, target_uid, fixed_node)
        if err:
            return False, err

        commit_file_to_branch(
            repo_full_name, branch_name, target_file, patched_content, commit_msg
        )
        log.info(f"node_replace patch committed to {target_file} (uid={target_uid})")
        return True, ""

    elif patch_mode == "tree_op":
        original_content = candidate_files.get(target_file)
        if not original_content:
            return False, f"content of {target_file} not available"

        patched_content, err = _apply_tree_op(original_content, entry)
        if err:
            return False, err

        commit_file_to_branch(
            repo_full_name, branch_name, target_file, patched_content, commit_msg
        )
        log.info(f"tree_op '{entry.get('operation')}' committed to {target_file}")
        return True, ""

    elif patch_mode == "full_rewrite" and entry.get("rewritten_bot"):
        rewritten = entry["rewritten_bot"]
        try:
            json.loads(rewritten)
        except json.JSONDecodeError as e:
            reason = f"rewritten_bot is not valid JSON: {e}"
            log.warning(f"{target_file}: {reason}")
            return False, reason

        commit_file_to_branch(
            repo_full_name, branch_name, target_file, rewritten, commit_msg
        )
        log.info(f"Full rewrite committed to {target_file} on {branch_name}")
        return True, ""

    return False, f"unsupported or incomplete patch_mode '{patch_mode}'"


async def fix(input: FixIn) -> FixOut:
    log.info(f"SpectreCodingAgent — process={input.process_name}")

    support_handle = _SUPPORT_HANDLE_FALLBACK

    # ── 1. Find repo ──────────────────────────────────────────────────────────
    repo_full_name = find_repo_by_process(input.process_name)
    if not repo_full_name:
        log.warning(f"No GitHub repo found for process: {input.process_name}")
        return _empty_out(
            f"SpectreAI could not find a code repository for '{input.process_name}'. "
            f"Please contact {support_handle} for manual investigation.",
        )

    # ── 2. Duplicate check ────────────────────────────────────────────────────
    existing_url = check_duplicate(repo_full_name, input.process_name)
    if existing_url:
        log.info(f"Duplicate PR found — returning existing: {existing_url}")
        return FixOut(
            process_name=input.process_name,
            repo=repo_full_name,
            pr_url=existing_url,
            files_changed=[],
            fix_description="Duplicate — existing PR already open.",
            llm_confidence="",
            is_duplicate=True,
            message=f"An open SpectreAI PR already exists for this process: {existing_url}",
        )

    # ── 3. Fetch file listing ─────────────────────────────────────────────────
    safe_name = re.sub(r"[^a-z0-9-]", "-", input.process_name.lower()).strip("-")
    branch_name = f"spectre-fix/{safe_name}"

    scan_results = fetch_bot_listing(repo_full_name)
    repo_summary = _build_repo_summary(scan_results)
    log.info(f"Fetched listing of {len(scan_results)} bot files")

    # ── 4. LLM call 1: file selection ─────────────────────────────────────────
    selection = await select_target_files(input.diagnosis, repo_summary)
    candidates = selection.get("candidates", [])[:5]
    selection_confidence = selection.get("confidence", "Low")
    log.info(
        f"File selection: candidates={candidates} confidence={selection_confidence}"
    )

    if not candidates:
        log.warning("LLM could not identify candidate files — opening report-only PR")
        fix_result = _no_fix_result(
            "LLM could not identify the relevant file from repo structure", "Low"
        )
        try:
            ensure_branch(repo_full_name, branch_name)
        except Exception as e:
            log.error(f"Could not create branch '{branch_name}': {e}")
            return _empty_out(f"SpectreAI could not access the repository. Please contact {support_handle}.")
    else:
        # ── 5. Fetch candidate file contents ──────────────────────────────────
        candidate_files = fetch_bot_contents(repo_full_name, candidates)

        if not candidate_files:
            fix_result = _no_fix_result(
                "Candidate files identified but could not be read", "Low"
            )
        else:
            # ── 6a. Search SQLite KB for prior fix ────────────────────────────
            prior_fix = search_similar(input.process_name, input.issue_type)
            if prior_fix:
                log.info(f"Found prior fix in KB: {prior_fix[:80]}")

            # ── 6b. LLM call 2: analyse and fix ───────────────────────────────
            try:
                fix_result = await analyse_and_fix(
                    input.diagnosis,
                    input.recommended_action,
                    candidate_files,
                    prior_fix=prior_fix,
                    failure_category=input.issue_type,
                )
            except Exception as e:
                log.error(f"LLM fix analysis failed: {e}")
                fix_result = _no_fix_result(f"AI fix analysis failed — {e}", "Low")

            log.info(
                f"Fix analysis: can_fix={fix_result.get('can_fix')} confidence={fix_result.get('confidence')}"
            )

            if "confidence" in fix_result:
                fix_result["confidence"] = fix_result["confidence"].capitalize()

            # ── 7. Create branch (only now that we know we have something to commit) ──
            try:
                ensure_branch(repo_full_name, branch_name)
            except Exception as e:
                log.error(f"Could not create branch '{branch_name}': {e}")
                return _empty_out(
                    f"SpectreAI could not access the code repository for '{input.process_name}'. "
                    f"Please contact {support_handle} for manual investigation.",
                )

            # ── 8. Apply patches ───────────────────────────────────────────────
            if fix_result.get("can_fix"):
                fixes = fix_result.get("fixes", [])
                if not fixes:
                    log.warning(
                        "LLM returned can_fix=true but fixes=[] — treating as report-only"
                    )
                    fix_result["can_fix"] = False
                    fix_result["_patch_results"] = []
                    try:
                        _commit_report(repo_full_name, branch_name, input, fix_result)
                    except Exception as ce:
                        log.warning(f"Report commit failed (continuing to PR): {ce}")
                else:
                    # Deduplicate by target_file — keep last entry per file
                    seen = {}
                    for entry in fixes:
                        seen[entry.get("target_file", "")] = entry
                    fixes = list(seen.values())

                    patch_results = []
                    for entry in fixes:
                        target_file = entry.get("target_file", "")
                        target_uid = entry.get("target_node_uid", "")
                        patched, skip_reason = _apply_fix_entry(
                            entry, candidate_files, repo_full_name, branch_name
                        )
                        if not patched:
                            log.warning(
                                f"Patch skipped for {target_file}: {skip_reason}"
                            )
                        patch_results.append(
                            {
                                "target_file": target_file,
                                "target_activity": entry.get("target_activity", ""),
                                "patch_mode": entry.get("patch_mode", ""),
                                "patched": patched,
                                "skip_reason": skip_reason,
                                "target_node_uid": target_uid,
                                "fixed_node": entry.get("fixed_node", {}),
                                "rewritten_bot": entry.get("rewritten_bot", ""),
                                "commit_message": entry.get("commit_message", ""),
                            }
                        )

                    fix_result["_patch_results"] = patch_results
                    any_patched = any(r["patched"] for r in patch_results)
                    if not any_patched:
                        try:
                            _commit_report(
                                repo_full_name, branch_name, input, fix_result
                            )
                        except Exception as ce:
                            log.warning(
                                f"Report commit failed (continuing to PR): {ce}"
                            )
            else:
                fix_result["_patch_results"] = []
                try:
                    _commit_report(repo_full_name, branch_name, input, fix_result)
                except Exception as ce:
                    log.warning(f"Report commit failed (continuing to PR): {ce}")

    # ── Build labels ──────────────────────────────────────────────────────────
    llm_confidence = fix_result.get("confidence", "Low")
    failure_category = fix_result.get("failure_category", "unknown")
    patch_results = fix_result.get("_patch_results", [])
    any_patched = any(r["patched"] for r in patch_results)
    labels = ["bug", "spectre-ai", failure_category]
    if llm_confidence == "Low" or not fix_result.get("can_fix"):
        labels.append("needs-human-review")

    files_changed = [r["target_file"] for r in patch_results if r["patched"]]

    # ── Assignee: last committer on primary file, fallback to CODEOWNERS ─────
    primary_file = (
        files_changed[0] if files_changed else (candidates[0] if candidates else None)
    )
    assignee = None
    if primary_file:
        assignee = get_last_committer(repo_full_name, primary_file)
    if not assignee:
        assignee = get_codeowner(repo_full_name)

    # ── KB note for PR body ───────────────────────────────────────────────────
    prior_fix = locals().get("prior_fix", "")
    candidate_files = locals().get("candidate_files", {})
    similar_fix_note = prior_fix if candidates and candidate_files else ""
    if not similar_fix_note:
        issue_type_label = fix_result.get("issue_type_label", "")
        if issue_type_label and issue_type_label not in ("Unknown", ""):
            similar_fix_note = search_similar(input.process_name, issue_type_label)

    # ── Open PR ───────────────────────────────────────────────────────────────
    # High confidence + code patched → ready PR; otherwise draft
    is_draft = not (any_patched and llm_confidence == "High")
    pr_title = _build_pr_title(input, fix_result, any_patched)
    pr_body = _build_pr_body(
        input,
        fix_result,
        any_patched,
        selection_confidence,
        branch_name,
        similar_fix_note,
        is_draft=is_draft,
    )
    try:
        pr_url = create_draft_pr(
            repo_full_name, branch_name, pr_title, pr_body, labels, assignee,
            draft=is_draft,
        )
    except Exception as e:
        log.error(f"PR creation failed: {e}")
        return _empty_out(
            f"SpectreAI analysed the issue but could not submit the fix for review. "
            f"Please contact {support_handle} for manual investigation.",
        )
    log.info(f"Draft PR opened: {pr_url}")

    # ── Save fix outcome to SQLite KB ─────────────────────────────────────────
    if any_patched:
        try:
            save_fix(
                process_name=input.process_name,
                issue_type=fix_result.get(
                    "issue_type_label", input.issue_type or "unknown"
                ),
                diagnosis=input.diagnosis,
                fix_summary=fix_result.get("explanation", ""),
                pr_url=pr_url,
            )
        except Exception as e:
            log.warning(f"KB save failed (non-fatal): {e}")

    return FixOut(
        fixed=any_patched,
        pr_url=pr_url,
        repo_full_name=repo_full_name,
        branch_name=branch_name,
        files_changed=files_changed,
        fix_description=fix_result.get("explanation", ""),
        llm_confidence=llm_confidence,
        is_duplicate=False,
        message=f"Draft PR opened: {pr_url}"
        + (" (code patched)" if any_patched else " (report only)"),
    )


def _no_fix_result(reason: str, confidence: str) -> dict:
    return {
        "can_fix": False,
        "patch_mode": "none",
        "fixes": [],
        "explanation": reason,
        "commit_message": "",
        "confidence": confidence,
        "issue_type_label": "Unknown",
        "failure_category": "unknown",
        "caveats": [],
        "_patch_results": [],
    }


def _empty_out(message: str) -> FixOut:
    return FixOut(
        fixed=False,
        pr_url="",
        repo_full_name="",
        branch_name="",
        files_changed=[],
        fix_description=message,
        llm_confidence="",
        is_duplicate=False,
        message=message,
    )


def _build_pr_title(input: FixIn, fix_result: dict, patched: bool) -> str:
    tag = "Fix" if patched else "Report"
    return f"[SpectreAI {tag}] {input.process_name}"


def _build_pr_body(
    input: FixIn,
    fix_result: dict,
    patched: bool,
    selection_confidence: str = "Low",
    branch_name: str = "",
    similar_fix_note: str = "",
    is_draft: bool = True,
) -> str:
    status = "Code change applied" if patched else "Report only — manual fix required"
    patch_results = fix_result.get("_patch_results", [])

    diff_section = ""
    if patch_results:
        diff_section = "\n### Changes\n"
        for r in patch_results:
            file_label = (
                f"`{r['target_file']}`" if r["target_file"] else "see diagnosis"
            )
            activity_label = (
                f"`{r['target_activity']}`" if r["target_activity"] else "unknown"
            )

            if r["patched"] and r["patch_mode"] in ("node_replace", "tree_op"):
                diff_section += (
                    f"\n#### {file_label} — {activity_label}\n"
                    f"> Change committed — review the diff in this PR for exact changes.\n"
                )
            elif r["patched"] and r["patch_mode"] == "full_rewrite":
                diff_section += (
                    f"\n#### {file_label} — {activity_label}\n"
                    f"> Full file rewrite committed — review the diff in this PR for exact changes.\n"
                )
            elif (
                not r["patched"]
                and r["patch_mode"] == "full_rewrite"
                and r.get("rewritten_bot")
            ):
                truncated = r["rewritten_bot"][:3000]
                suffix = "...[truncated]" if len(r["rewritten_bot"]) > 3000 else ""
                diff_section += (
                    f"\n#### {file_label} — {activity_label} ⚠️ not applied\n"
                    f"> **Rewrite not committed:** {r['skip_reason']}\n\n"
                    f"**Proposed rewrite:**\n```xml\n{truncated}{suffix}\n```\n"
                )
            else:
                diff_section += (
                    f"\n#### {file_label} — {activity_label} ⚠️ not applied\n"
                    f"> {r['skip_reason']}\n"
                )

    caveats = fix_result.get("caveats") or []
    caveats_section = ""
    if caveats:
        items = "\n".join(f"- {c}" for c in caveats)
        caveats_section = f"\n### Developer Checks Required\n> ⚠️ SpectreAI could not verify these automatically — please review before merging:\n\n{items}\n"

    similar_section = ""
    if similar_fix_note:
        truncated = similar_fix_note[:800]
        suffix = "…" if len(similar_fix_note) > 800 else ""
        similar_section = f"\n### Similar Past Fix (from SpectreKB)\n> SpectreAI found a related fix in the knowledge base — review before merging:\n\n{truncated}{suffix}\n"

    return (
        f"## SpectreAI Coding Agent — {status}\n\n"
        + (f"> ⚠️ This is a **draft PR**. Review carefully before merging.\n\n" if is_draft else "")
        +
        f"| Field | Value |\n|---|---|\n"
        f"| Process | {input.process_name} |\n"
        f"| Issue | {fix_result.get('issue_type_label', 'Unknown')} |\n"
        f"| Investigation confidence | {input.confidence} |\n"
        f"| LLM fix confidence | {fix_result.get('confidence', 'Low')} |\n\n"
        f"### Diagnosis\n{input.diagnosis}\n\n"
        f"### Recommended Action\n{input.recommended_action}\n\n"
        f"### Fix Analysis\n{fix_result.get('explanation', '')}"
        f"{diff_section}"
        f"{caveats_section}"
        f"{similar_section}\n"
        f"---\n*Raised automatically by SpectreCodingAgent — review before merging*"
    )


if __name__ == "__main__":
    result = asyncio.run(
        fix(
            FixIn(
                process_name="101_SpectreAI_AA_Bot",
                diagnosis="List index out of bounds: $vlsUserNAme[1]$ accessed without bounds check",
                recommended_action="Add a list size check before accessing vlsUserNAme[1]. If list is empty, log error and exit gracefully.",
                confidence="High",
            )
        )
    )
    print(result)
