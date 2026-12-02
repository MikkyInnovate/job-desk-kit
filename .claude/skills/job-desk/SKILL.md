---
name: job-desk
description: Orchestrator for the candidate's autonomous job search engine. Runs the pipeline fetch → eligibility → match → package → claim-check → apply → track, dispatching the job-matcher, job-writer, job-applier and job-analyst agents with strict JSON contracts, and stopping at human gates. Use when the user says "run the job desk", "find jobs", "apply", "job search status", "daily run", or anything about the job agent.
---

# Job Desk (orchestrator)

Project: the folder that contains `src/desk.py` (the repo root). Python: the project's virtualenv (`.venv/bin/python`, or `python` after activating it). All state lives in `data/jobs.db` (SQLite). The CLI is `src/desk.py`. Agents never write to the DB directly: they write JSON files, and `desk.py ingest-*` validates and loads them.

## Pipeline (one "run")

| Step | Who | Command / contract |
|---|---|---|
| 0 Pay check | the candidate | **Before every research run**, ask with AskUserQuestion: "What pay are you targeting this run?" (options in USD/yr, e.g. $30k+, $50k+, $80k+, Any; Other for a custom number, local currency or monthly converted). Then `desk.py set-pay --min <usd_per_year> --note "<their words>"`. Jobs posting a max below it become `underpaid`; jobs with no posted pay stay in, flagged. |
| 1 Fetch (company-first) | script | Job boards (Himalayas, Remotive, RemoteOK, Jobicy, WWR, Working Nomads) are DISCOVERY ONLY: they reveal who is hiring a designer; `fetch` then finds that company's OWN careers board (Greenhouse, Lever, Ashby, Workable, Recruitee, SmartRecruiters, matched by job title) and only those postings become applications. Companies with no findable board become outreach leads. Never apply through a job board. |
| 1b Filter | script | `desk.py fetch`: all sources → normalise → dedupe → title filter → eligibility (yes = can hire from config `home`, global = visa sponsorship/relocation, region unstated or international contract; no = explicit citizens-only/no-sponsorship/must-be-authorised) |
| 2 Match | `job-matcher` agent | `desk.py export-match --limit 40` → `data/queue/match-*.json`; agent writes `data/out/match-*.json`; `desk.py ingest-matches` |
| 3 Gate 1 | the candidate (or the autopilot rule) | localhost queue: Pursue / Skip. Only score ≥ `config.min_score` (75) reaches the queue |
| 4a Tailored CV | `job-resume-writer` agent | EVERY job gets its own CV: writes `packages/<id>/resume.json` (headline, summary, rewritten bullets, projects, skills order, keyword gaps) |
| 4b Package | `job-writer` agent | `desk.py export-package <id>` (run before 4a) → agent writes `packages/<id>/`; after 4a+4b, `desk.py render-cv <id>` (renders resume.json) and `desk.py claim-check <id>` (must PASS). Queue app: `.venv/bin/python src/server.py` → localhost:10131 |
| 5 Gate 2 | the candidate until 50 clean packages in a row (`desk.py report` (clean_streak)) | approve / edit |
| 6 Apply | `job-applier` agent | `desk.py apply <id>` (Playwright). Escalations → `status=needs_you` |
| 7 Track + report | `job-analyst` agent | `desk.py report`; calibrates thresholds weekly |

## Hard rules (never break, whatever the volume target)
1. Never invent a fact. Only `profile/profile.yaml` facts with status `verified` or `unverified` may appear; `blocked` ones never. `claim-check` enforces this.
2. Never solve or bypass a CAPTCHA, never automate LinkedIn, never log in on the candidate's behalf with typed passwords.
3. Legal declarations (right to work, visa sponsorship, criminal record, salary history, demographics, relocation commitments) always escalate to the candidate.
4. Respect `config.yaml` daily caps and `PAUSE` file: if `data/PAUSE` exists, do nothing but report.
5. Never mention anything in `profile.never_claim`, and never write anything matching `config.blocked_phrases`.

## Dispatch rules
- Spawn at most 2 agents at a time (keeps usage cost down). Matcher batches 40 jobs per call.
- Give each agent only the file paths in its contract, never the whole conversation.
- After every step print a one-line status: `fetched N · eligible N · matched N · packaged N · applied N · needs you N`.
- When the candidate must act, run `.claude/bin/alert.sh`.

## Cold outreach track (runs alongside applications)
| Step | Who | Command |
|---|---|---|
| O1 Leads | script | `desk.py leads` (hiring companies with no careers board + high-fit companies) |
| O2 Scout | `job-scout` agent | `desk.py export-scout --limit 5` → agent writes `data/out/scout-*.json` → `desk.py ingest-scout` (runs our own email finder: site pages, GitHub commit pattern, Gravatar) |
| O3 Write | `job-outreach-writer` agent | `desk.py export-outreach <lead>` → `packages/lead-<id>/email.md, followup.md, claims.json` → `desk.py outreach-check <lead>` |
| O4 Gate | the candidate | queue → Outreach: edit, Approve, then Send now (shares the daily email cap) |
| O5 Follow-up | script | one follow-up after 5 days if no reply: `desk.py send-outreach <lead> --followup` |

Email rules: only send to `verified` or `pattern` addresses, never a `guess`. Max one follow-up. Stop on any reply. Every email ends with the opt-out line.

## Our own email finder ("our Hunter", src/finder.py → find2)
Pattern database built from free public sources: PGP keyserver domain search (names + emails), GitHub org commits + public members, company site + sitemap pages, Gravatar checks. Every real address is stored in `known_emails`; each domain's format is voted into `email_patterns` (e.g. stripe.com first@ 51/71). Confidence: verified (exact address seen / Gravatar) · pattern (≥2 named addresses, ≥60% share) · guess (never sent). Re-check all guessed contacts: `python -c "import sys;sys.path.insert(0,'src');import outreach;outreach.refind()"`. Optional extras: Hunter.io key in `.env` as `HUNTER_API_KEY` (`desk.py hunter`); an SMTP mailbox check needs a server with port 25 (blocked on most home networks). Never use Microsoft/Google login-page probing.

## Hands-off schedule
Optional: schedule `python src/outreach.py` daily (cron, launchd or Task Scheduler; see SETUP.md). It does: reply check (IMAP, read-only) → follow-ups due (day 5, once) → new emails that PASS the fact check, up to `caps.emails` . Applications: filled off-screen; sites with a CAPTCHA puzzle go to the queue's Finish batch (the candidate solves, never bypassed).

## Lead source: HN "Who is hiring?" (best free source of verified emails)
`src/hn.py <story_id...>` pulls design-hiring posts from the monthly thread (find ids via hn.algolia.com search, author whoishiring). Emails written in a company's own post count as verified. Writers must phrase older posts as "if the design role from your HN post is still open". Run on each new monthly thread (1st weekday of the month).
