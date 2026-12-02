# Job Desk

An AI job-search desk you run from your own AI coding agent. It finds remote design jobs on companies' own careers pages, checks you can be hired from where you live, scores each job against your real profile, writes a tailored CV and cover note for each one, fills the application form, and drafts cold emails to design leads. **You approve everything before it's sent.**

Built for designers, but the role list in `config/config.yaml` can be changed.

## What it will never do
- Invent a fact. Every sentence that mentions your work must cite something in `profile/`, and `claim-check` blocks the package if it doesn't.
- Solve CAPTCHAs, automate LinkedIn, or log in for you.
- Answer legal, visa, salary or demographic questions. Those always come back to you.

## Setup (about 15 minutes)

**1. Install** (Python 3.9+):
```bash
cd job-desk-kit
python3 -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
```

**2. Tell it who you are.** Replace the example person ("Ada Example") in all three files:
- `config/config.yaml`: your name, contact links, **home country** (this decides which jobs you're eligible for), roles, caps and screening answers. Search for `CHANGE ME`.
- `profile/resume.json`: your master CV. Give each job and project a short `id`.
- `profile/profile.yaml`: the facts agents are allowed to use. Put every number you might quote under `metrics`, each with a `status` (`verified`, `unverified` or `blocked`). Use `never_claim` for anything off-limits.

Tip: give your AI agent your current CV and say *"fill profile/resume.json and profile/profile.yaml from this. Use only what's in the CV, and mark anything you're unsure of `unverified`."* Then check what it wrote.

**3. Email (optional, only needed for sending emails):** `cp .env.example .env`, then add a Gmail **app password** (Google Account → Security → 2-Step Verification → App passwords). Never commit `.env`.

**4. Check it runs:**
```bash
python src/desk.py fetch      # pulls jobs (takes a few minutes)
python src/desk.py status
```

## Connecting your AI agent
- **Claude Code:** open this folder with `claude`. The `job-desk` skill and seven agents in `.claude/` load automatically. Say **"run the job desk"**, **"find jobs"** or **"job search status"**.
- **Codex, Cursor, Gemini CLI or another agent:** open this folder. `AGENTS.md` tells the agent how to run the pipeline. The role instructions are in `.claude/agents/*.md`, and the agent should read the matching file before each step.

## The queue (where you approve)
```bash
python src/server.py          # → http://localhost:10131
```
Pursue or skip each job, then read the package (CV PDF, note, answers) and approve it. Begin with `autopilot: false`.

## Pipeline
fetch → eligibility → **match** (agent) → you: pursue? → **tailored CV + note** (agents) → claim-check → you: approve → **apply** (Playwright) → report.
Outreach track: leads → **scout** (agent) → email finder → **write** (agent) → claim-check → you: approve → send → one follow-up after 5 days.

Daily follow-ups (optional): schedule `python src/outreach.py` once a day with cron, launchd or Task Scheduler.

Pause everything: `touch data/PAUSE`.
