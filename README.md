# SpectreAI — Autonomous Bot Failure Response for Automation Anywhere

SpectreAI is a two-agent autonomous pipeline that detects, diagnoses, and surgically fixes failed **Automation Anywhere (A360)** bots — no human intervention required from alert to pull request.

---

## How It Works

```
  AA Control Room fails
         │
         ▼
  SpectreInvestigationAgent
  ┌──────────────────────────────────────────────────────┐
  │  1. Fetch ERROR-level logs from AA Control Room      │
  │  2. Categorise failure type (list-bounds, selector,  │
  │     credential, api, etc.)                           │
  │  3. Diagnose root cause via Mantle LLM               │
  │  4. Save incident to SQLite knowledge base           │
  └──────────────────────────────────────────────────────┘
         │  InvestigateOut (diagnosis, issue_type, confidence)
         ▼
  SpectreCodingAgent
  ┌──────────────────────────────────────────────────────┐
  │  1. Find GitHub repo by process name topic           │
  │  2. Check for duplicate open PRs                     │
  │  3. Fetch .bot file listing via GitHub API           │
  │  4. LLM selects the relevant .bot file(s)            │
  │  5. LLM analyses nodes and produces a surgical fix   │
  │  6. Apply patch directly to bot JSON (tree surgery)  │
  │  7. Commit patched file, open GitHub draft PR        │
  └──────────────────────────────────────────────────────┘
         │
         ▼
  GitHub Draft PR — ready for human review & merge
```

---

## Patch Modes

SpectreAI uses three patch strategies depending on the fix complexity:

| Mode | When used | What happens |
|---|---|---|
| `node_replace` | Attribute-level fix (wrong value, bad expression) | LLM provides a corrected node; Python swaps it in-place using uid-based tree search |
| `tree_op / insert_parent` | Structural fix (wrap node in if-guard) | LLM provides only the new wrapper node; Python does tree surgery — moves original node intact as the first child |
| `full_rewrite` | Last resort | LLM rewrites the entire `.bot` JSON (only viable for small bots) |

### Why `tree_op` exists

AA `.bot` files are single-line minified JSON with `uiObject` blobs (base64-encoded DOM snapshots, often 10–50 KB each). Sending the full node to the LLM for a structural fix causes truncation and returns invalid JSON. With `tree_op`, the LLM describes *only the new wrapper node* (a few hundred bytes), and Python moves the original node — including its full blob — inside it.

---

## Demo Scenario

The canonical demo uses `101_SpectreAI_AA_Bot`, which fails with:

```
Invalid argument supplied to 'list', index '1' is invalid or out of bound
```

**Root cause:** The Capture activity accesses `$vlsUserNAme[1]$` without first checking whether the list has at least one element.

**Fix:** SpectreAI wraps the Capture node in an `if` guard using `listSize($vlsUserNAme$) >= 2`, preserving the original node in full.

---

## Project Structure

```
SpectreAA/
├── main.py                        # CLI entry point — wires both agents together
├── agents/
│   ├── investigation/
│   │   ├── agent.py               # SpectreInvestigationAgent — orchestrates investigation
│   │   ├── aa_client.py           # Automation Anywhere Control Room API client
│   │   ├── llm.py                 # Mantle LLM: diagnosis prompt + parsing
│   │   ├── kb.py                  # SQLite knowledge base — incident storage
│   │   ├── mantle_client.py       # Mantle LLM HTTP client
│   │   └── logger.py
│   └── coding/
│       ├── agent.py               # SpectreCodingAgent — orchestrates fix flow
│       ├── github_client.py       # GitHub API: repo search, file fetch, branch, PR
│       ├── llm.py                 # Mantle LLM: file selection + fix analysis prompts
│       ├── kb.py                  # SQLite knowledge base — fix storage
│       ├── auth.py                # Mantle token resolution
│       ├── mantle_client.py       # Mantle LLM HTTP client
│       └── logger.py
├── spectre_kb.db                  # SQLite KB (auto-created on first run)
├── .env                           # Secrets (not committed)
└── requirements.txt
```

---

## Setup

### Prerequisites

- Python 3.11+
- Access to Automation Anywhere A360 Control Room
- Mantle LLM API access (Intuit internal)
- GitHub personal access token with `repo` scope

### Install

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### Configure `.env`

```env
# Automation Anywhere
AA_BASE_URL=https://<tenant>.my.automationanywhere.digital
AA_USERNAME=your-username
AA_PASSWORD=your-password

# GitHub
GITHUB_TOKEN=ghp_...

# Mantle LLM
MANTLE_API_KEY=...
MANTLE_BASE_URL=https://...

# Optional
SPECTRE_SUPPORT_HANDLE=@your-team-handle
```

---

## Usage

### Interactive mode (recommended for demos)

```bash
python main.py --demo
```

SpectreAI will prompt for:
- Bot/process name
- Issue description
- Date and time of failure (IST — auto-converted to UTC)
- Team name

### Command-line mode

```bash
# With an exact failure timestamp (UTC ISO)
python main.py --process "101_SpectreAI_AA_Bot" --error-time "2026-12-13T09:16:00Z"

# Look back N hours from now
python main.py --process "101_SpectreAI_AA_Bot" --hours 24
```

### Demo mode flag

`--demo` suppresses internal INFO/DEBUG logs and adds pacing pauses for a clean narrative presentation.

---

## GitHub Repository Requirements

For SpectreAI to find a bot's source repo, the GitHub repository must have the **bot's process name** set as a repository **topic**.

Example: for process `101_SpectreAI_AA_Bot`, the GitHub repo at `Persistent-Nithin/101_SpectreAI_AA_Bot` must have `101_SpectreAI_AA_Bot` (lowercased, hyphens allowed) as a topic.

---

## LLM Integration

Both agents use **Mantle LLM** (Intuit's internal OpenAI-compatible gateway).

### Variable Map Injection

Before sending bot nodes to the LLM for fix analysis, SpectreAI scans all relevant nodes for AA variable expressions matching `$varName[index]$`. These are extracted and injected into the prompt as a **VARIABLES FOUND IN NODES** section. This prevents the LLM from inventing placeholder names like `yourListVariable` — it must use the exact variable references found in the bot.

### Blob Stripping

AA `.bot` files contain `uiObject` blobs in many nodes — base64-encoded DOM snapshots used by selectors. These are stripped before sending to the LLM to stay within context limits:

- **Logic failures** (list-bounds, data, etc.): blobs stripped entirely
- **Selector failures**: blobs decoded, only selector-relevant fields kept (`DOMXPath`, `CSS Selector`, `HTML Name`, `HTML ID`, `Role`)

---

## Knowledge Base

SpectreAI maintains a local SQLite database (`spectre_kb.db`) with two tables:

| Table | Purpose |
|---|---|
| `incidents` | Investigation results: process, issue_type, diagnosis, recommended_action |
| `fixes` | Coding results: process, issue_type, fix_summary, PR URL |

Before each LLM call, SpectreAI queries the KB for similar past incidents/fixes by process name and issue type. Relevant history is injected into the prompt to improve fix quality over time.

---

## Pull Request Behaviour

| Condition | PR type |
|---|---|
| High confidence + code patched | Ready PR |
| Medium/Low confidence or report-only | Draft PR + `needs-human-review` label |
| Duplicate open PR detected | Returns existing PR URL, no new PR |

PR labels are auto-assigned: `bug`, `spectre-ai`, `<failure_category>`, and optionally `needs-human-review`.

The assignee is resolved by: (1) last committer on the patched file, falling back to (2) CODEOWNERS entry.

---

## Failure Categories

The LLM classifies each failure into one of:

| Category | Description |
|---|---|
| `list-bounds` | List index accessed without size check |
| `credential` | Missing or invalid credentials |
| `data` | Null or unexpected data value |
| `api` | External API call failure |
| `config` | Environment or config mismatch |
| `exception-handling` | Unhandled exception path |
| `selector` | UI element selector failure |
| `unknown` | Could not classify |

---

## Running the Demo End-to-End

1. Ensure the demo bot `101_SpectreAI_AA_Bot` has been run (and failed) on your AA tenant
2. Note the approximate failure time in IST
3. Run:

```bash
python main.py --demo
```

4. When prompted:
   - **Bot name:** `101_SpectreAI_AA_Bot`
   - **Description:** `List index out of bounds on vlsUserNAme`
   - **Date:** `2026-12-13` (or the actual date)
   - **Time:** `2:46 PM` (or the actual time IST)
   - **Team:** `RPA`

SpectreAI will fetch the AA logs, diagnose the error, locate the GitHub repo, apply a `tree_op/insert_parent` fix wrapping the failing Capture node in an if-guard, and open a GitHub draft PR.

---

## Known Limitations

- AA `.bot` files only: does not support UiPath XAML, Python scripts, or other automation formats in this edition
- Single-tenant AA: configured for one AA Control Room tenant via `.env`
- GitHub only: source repositories must be on `github.com` (not GitHub Enterprise or GitLab)
- Mantle LLM: requires Intuit network or VPN access
- `full_rewrite` patch mode is unreliable for bots larger than ~20 KB due to LLM context limits; `tree_op` and `node_replace` are preferred

---

## Contributing

1. Each agent is fully independent — changes to `agents/investigation/` do not affect `agents/coding/`
2. Add new patch modes in `agents/coding/agent.py` (`_apply_fix_entry`) and register the schema in `agents/coding/llm.py` (`_build_prompt`)
3. Test new failure scenarios by running `python agents/investigation/agent.py` and `python agents/coding/agent.py` directly — each has a `__main__` block

---

*Built for the Automation Anywhere hackathon — SpectreAI: see the ghost before the outage does.*
