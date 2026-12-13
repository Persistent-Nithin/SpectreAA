# SpectreAI — Demo Script

---

## Opening

Every time an RPA bot fails in production, someone gets paged.

A developer opens the Control Room, digs through logs, figures out what broke, finds the source file, writes a fix, raises a PR. Thirty to sixty minutes of skilled developer time — per incident.

SpectreAI eliminates that loop entirely.

It is an autonomous failure response system for Automation Anywhere. When a bot fails, SpectreAI diagnoses the root cause, locates the broken code, generates a fix, and opens a pull request — with no human involvement beyond reporting the failure.

In production, SpectreAI runs as a cloud-hosted service. A user reports a failure the way they already would — a message in a support Slack channel, or a ServiceNow ticket — and SpectreAI picks it up automatically. No terminal, no scripts, no developer intervention to even start the process.

Today I am triggering it from the terminal to walk you through exactly what happens under the hood.

---

## The Failure

Here in the AA Control Room, you can see a failed run of `101_SpectreAI_AA_Bot`.

The error is: *"Invalid argument supplied to 'list', index '1' is invalid or out of bound."*

A list index error — the bot tried to access the second item in a list that turned out to have only one. Classic dynamic data problem. Without SpectreAI, a developer now needs to find this log, understand the error, locate the right node in the bot file, write a fix, and raise a PR.

Here is the source repository. No fix exists yet.

---

## The Demo

Back in the terminal. In production this input would come from a ServiceNow ticket or a Slack message in your RPA support channel — SpectreAI would parse it automatically. Here I am entering it manually to show what the system receives:

```
python main.py --demo
```

It asks for four things:

- **Bot name** — `101_SpectreAI_AA_Bot`
- **Issue description** — `Bot failed with list index error on OrangeHRM data fetch`
- **Date of failure** — `2026-12-13`
- **Time IST** — `2:30 PM`

That is the entire human input. In a live deployment, even this step is automated — the user just files the ticket or drops a message, and SpectreAI starts working.

**SpectreInvestigationAgent** connects to the AA Control Room, finds the failed execution, pulls the error logs, and sends them to a diagnosis agent for analysis. Before it responds, it also checks the SpectreAI Knowledge Base — a record of every past incident, diagnosis, and fix. If this same pattern has been seen before, that context is factored into the diagnosis. In this demo the KB is a local SQLite store; in a live environment it would be a vector database, enabling semantic similarity search across thousands of past incidents. It comes back with a high-confidence finding: a missing bounds check before accessing index 1 of a dynamic list. It knows exactly what broke and why.

If the investigation agent cannot find a matching failure in the given time window — say the bot name was entered incorrectly, or the window was too narrow — it does not silently fail. It responds immediately: tells the user no actionable error was found, suggests widening the window or verifying the process name, and in a live deployment would post that response directly back into the ServiceNow ticket or Slack thread. The user can then correct the details and resubmit, or choose to escalate directly to a developer — SpectreAI handles the hand-off, attaching everything it found so the developer is not starting from scratch.

**SpectreCodingAgent** then takes over. It locates the GitHub repository, reads the bot file, extracts the relevant command node, and asks a code-generation agent to produce a fix. It creates a branch, commits the corrected node — and nothing else — and opens a pull request.

Not every failure is automatically fixable. If the coding agent cannot produce a confident fix — the error is too ambiguous, the root cause spans multiple systems, or confidence is below threshold — it does not guess. It opens a draft PR instead, populated with the full diagnosis, the relevant code context, and a clear explanation of what it could not resolve. A developer picks it up with everything already in front of them. The investigation work is done; they just need to write the fix.

There is also a category of failure SpectreAI deliberately does not fix: business exceptions. When the diagnosis points to a change in business logic or expected behaviour — not a code defect — SpectreAI does not raise a PR. Instead it responds back to the user with its findings and asks a simple question: does this require a Change Request? The user decides. If it does, they initiate the CR process with the full diagnosis already in hand. SpectreAI keeps the autonomy where it belongs — technical fixes are automated, business decisions stay with the team.

The terminal prints the PR link. That is the end of SpectreAI's job.

---

## The Pull Request

Here is the PR.

The description explains the root cause, what was changed, and why. The diff shows exactly one node modified: the capture command is now wrapped in a conditional that checks `listSize() >= 2` before proceeding, and logs a warning if the list is too short.

One addition. One deletion. No guesswork, no rewrite.

In production, SpectreAI automatically assigns the last person who committed to the repository as the reviewer — the person most familiar with that bot's code, without anyone having to look it up. A developer reviews, approves, and merges. The incident is closed.

---

## Close

What you just saw — from failure log to fix PR — took under two minutes.

No developer was paged. No log was manually read. No source file was manually opened.

In a live environment, the user would not even open a terminal. They file a ServiceNow ticket or post in a support channel. SpectreAI receives that, runs the full pipeline, and posts the PR link back — directly into the ticket or the thread.

SpectreAI is not a monitoring tool and it is not a ticketing system. It is the layer that sits between a failure and a fix, and closes that gap autonomously.

Every incident SpectreAI handles feeds back into the Knowledge Base. Over time it builds an institutional memory of your bot fleet — patterns, recurring failures, fixes that worked. The more it runs, the faster and more accurate it gets. In a large RPA environment, that compounding effect is significant.

This is the foundation. The same architecture extends to proactive detection, known-failure auto-remediation, and fleet-wide pattern analysis — without increasing the size of your RPA support team.

---
