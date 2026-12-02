# Job Desk: instructions for any AI agent

You run a job-search pipeline for the user (the candidate). The orchestration playbook is `.claude/skills/job-desk/SKILL.md`. **Read it first and follow it.** Each pipeline step names a role, and its full instructions are in `.claude/agents/<role>.md`:

| Step | Role file | Input → output |
|---|---|---|
| Match | `job-matcher.md` | `data/queue/match-*.json` → `data/out/match-*.json` |
| Tailored CV | `job-resume-writer.md` | `packages/<id>/job.json` → `packages/<id>/resume.json` |
| Package | `job-writer.md` | `packages/<id>/job.json` → `note.md`, `answers.json`, `claims.json` |
| Apply | `job-applier.md` | approved ids → `desk.py apply <id>` |
| Scout | `job-scout.md` | `data/queue/scout-*.json` → `data/out/scout-*.json` |
| Outreach | `job-outreach-writer.md` (+ `.claude/skills/cracked-cold-email/SKILL.md`) | `packages/lead-<id>/lead.json` → `email.md`, `followup.md`, `claims.json` |
| Report | `job-analyst.md` | `desk.py report --json` → `reports/<date>.md` |

If your tool supports sub-agents, give each one its role file plus only the input paths. If it doesn't, do the steps yourself in order, using the role file as your instructions.

Rules that override everything else:
1. The only facts about the candidate are in `profile/profile.yaml` and `profile/resume.json`. Never invent, inflate or use `blocked` facts. Run `python src/desk.py claim-check <id>`, which must PASS.
2. Never submit or send without the candidate's approval, unless `config.yaml` has `autopilot: true`.
3. Never solve CAPTCHAs, automate LinkedIn, or log in for the candidate. Legal, visa, salary and demographic questions go to the candidate.
4. If `data/PAUSE` exists, only report.
5. Never write to `data/jobs.db` directly. Write JSON, then run the matching `desk.py ingest-*` command.
