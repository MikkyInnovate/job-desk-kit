"""Steps 5–9 support: package export, CV render, claim check, Gmail send, report, trust."""
import html, json, re, smtplib, subprocess, sqlite3
from datetime import datetime, timezone, date
from email.message import EmailMessage
from pathlib import Path

import httpx, yaml

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "packages"
CFG = yaml.safe_load((ROOT / "config" / "config.yaml").read_text())
RESUME = json.loads((ROOT / "profile" / "resume.json").read_text())
PROFILE = yaml.safe_load((ROOT / "profile" / "profile.yaml").read_text())
ME = CFG.get("me", {})
CV_NAME = re.sub(r"[^A-Za-z0-9]+", "-", ME.get("full_name", "My Name")).strip("-") + "-CV.pdf"
PORTFOLIO = ME.get("portfolio", "")

def secret(env_name, keychain_service):
    """Read a secret from an environment variable, or (macOS) from the Keychain."""
    import os
    if os.environ.get(env_name): return os.environ[env_name].strip()
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() == env_name and v.strip(): return v.strip().strip('"').strip("'")
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", keychain_service, "-w"], capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None
    except FileNotFoundError:
        return None

def fact_index():
    """id -> text for every fact a package may cite (blocked ones excluded)."""
    idx = {}
    for e in RESUME["experience"]:
        idx[e["id"]] = " ".join([e["company"], e["role"], e.get("dates", ""), e.get("context", "")] + e["bullets"])
    for p in RESUME["projects"] + RESUME["more"]:
        idx[p["id"]] = f"{p['name']} {p.get('dates','')} {p['text']} {p.get('url','')}"
    for m in PROFILE["metrics"]:
        if m.get("status") != "blocked": idx[m["id"]] = m["claim"]
    idx["summary"] = RESUME["summary"]
    idx["awards"] = " ".join(f"{a['name']} {a['org']} {a['year']}" for a in RESUME["awards"] + RESUME["press"])
    idx["education"] = " ".join(f"{e['degree']} {e['school']} {e['dates']}" for e in RESUME["education"])
    idx["certs"] = " ".join(f"{c['name']} {c['issuer']} {c['year']}" for c in RESUME["certifications"])
    idx["skills"] = " ".join(i for g in RESUME["skills"] for i in g["items"])
    idx["portfolio"] = f"{PORTFOLIO} portfolio site"
    return idx

BLOCKED_PHRASES = CFG.get("blocked_phrases") or []  # regexes that must never appear in anything we send
NUM = re.compile(r"(?<![\w#])[\d][\d,.]*\s?(%|k\b|\+|x\b|m\b)?", re.I)

# ---------- resolve the real application form ----------
def resolve_ats(company, title):
    """Aggregator listing → company's own Greenhouse/Lever/Ashby posting (matched by title)."""
    import difflib
    base = re.sub(r"[^a-z0-9 ]", "", re.split(r",| s\.a\.| inc| ltd| llc| gmbh", company.lower())[0]).strip()
    toks = {base.replace(" ", ""), base.replace(" ", "-"), base.split(" ")[0]} - {""}
    for t in toks:
        for kind, url, get_jobs in (
            ("greenhouse", f"https://boards-api.greenhouse.io/v1/boards/{t}/jobs", lambda d: [(j["title"], j["absolute_url"]) for j in d.get("jobs", [])]),
            ("lever", f"https://api.lever.co/v0/postings/{t}?mode=json", lambda d: [(j["text"], j["hostedUrl"]) for j in d]),
            ("ashby", f"https://api.ashbyhq.com/posting-api/job-board/{t}", lambda d: [(j["title"], j["jobUrl"]) for j in d.get("jobs", [])])):
            try:
                r = httpx.get(url, timeout=15)
                if r.status_code != 200: continue
                jobs = get_jobs(r.json()); m = difflib.get_close_matches(title, [x[0] for x in jobs], n=1, cutoff=0.6)
                if m: return kind, dict(jobs)[m[0]]
            except Exception: pass
    return None, None

# ---------- step 5: package export ----------
def export_package(c, job_id):
    j = dict(c.execute("select * from jobs where id=?", (job_id,)).fetchone())
    m = c.execute("select data from matches where job_id=?", (job_id,)).fetchone()
    d = PKG / job_id; d.mkdir(parents=True, exist_ok=True)
    if j.get("apply_method") in ("other", None):
        kind, url = resolve_ats(j["company"], j["title"])
        if url:
            j["apply_method"], j["apply_url"] = kind, url
            c.execute("update jobs set apply_method=?, apply_url=? where id=?", (kind, url, job_id))
    questions = []
    gm = re.search(r"greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)/jobs/(\d+)", j.get("apply_url") or "")
    if gm:
        try:
            r = httpx.get(f"https://boards-api.greenhouse.io/v1/boards/{gm.group(1)}/jobs/{gm.group(2)}?questions=true", timeout=20).json()
            questions = [dict(label=q["label"], required=q.get("required"), type=(q.get("fields") or [{}])[0].get("type")) for q in r.get("questions", [])]
        except Exception: pass
    j.pop("hash", None)
    job = dict(job=j, match=json.loads(m["data"]) if m else None, form_questions=questions,
               allowed_evidence_ids=sorted(fact_index()), portfolio=PORTFOLIO)
    (d / "job.json").write_text(json.dumps(job, indent=1))
    return d

# ---------- CV render ----------
CSS = """body{font:10.5pt/1.42 'Helvetica Neue',Arial,sans-serif;color:#151515;margin:0}main{padding:34px 42px}
h1{font-size:22pt;margin:0;letter-spacing:-.01em}.hd{color:#555;margin:2px 0 6px}.ct a{color:#1f5fd1;text-decoration:none;margin-right:12px}
h2{font-size:9.5pt;letter-spacing:.06em;text-transform:uppercase;color:#1f5fd1;border-bottom:1px solid #ddd;padding-bottom:3px;margin:16px 0 6px}
.r{display:flex;justify-content:space-between;gap:12px}.r b{font-size:10.8pt}.r span{color:#666;white-space:nowrap;font-size:9.5pt}
.sub{color:#555;font-size:9.5pt;margin:0 0 2px}ul{margin:2px 0 8px;padding-left:16px}li{margin:1px 0}p{margin:3px 0}"""

def render_cv(job_id):
    d = PKG / job_id; t = json.loads((d / "resume.json").read_text())
    exp = {e["id"]: e for e in RESUME["experience"]}; pro = {p["id"]: p for p in RESUME["projects"] + RESUME["more"]}
    tex = {x["id"]: x for x in t.get("experience", []) if x.get("id") in exp}
    order = list(tex) + [i for i in exp if i not in tex]
    skills = [i for g in RESUME["skills"] for i in g["items"]]
    front = [s_ for s_ in t.get("skills_front", []) if s_ in skills]; skills = front + [s_ for s_ in skills if s_ not in front]
    e = html.escape
    links = " ".join(f'<a href="{l["url"]}">{e(l["text"])}</a>' for l in RESUME["contact"]["links"])
    out = [f"<!doctype html><meta charset=utf-8><title>{e(RESUME['name'])} CV</title><style>{CSS}</style><main><h1>{e(RESUME['name'])}</h1>",
           f"<p class=hd>{e(t.get('headline') or RESUME['headline'])} · {e(CFG['me'].get('location', RESUME['location']))} · Remote</p>",
           f"<p class=ct><a href='mailto:{RESUME['contact']['email']}'>{RESUME['contact']['email']}</a> {e(CFG['me'].get('phone',''))} {links}</p>",
           f"<h2>Summary</h2><p>{e((t.get('summary') or {}).get('text') or RESUME['summary'])}</p><h2>Experience</h2>"]
    for i in order:
        x = exp[i]; bullets = [b_["text"] for b_ in tex[i]["bullets"]] if i in tex and tex[i].get("bullets") else x["bullets"]
        out.append(f"<div class=r><b>{e(x['role'])}, {e(x['company'])}</b><span>{e(x['dates'])}</span></div>")
        sub = " · ".join(filter(None, [x.get("context"), x.get("location"), x.get("arrangement")]))
        if sub: out.append(f"<p class=sub>{e(sub)}</p>")
        out.append("<ul>" + "".join(f"<li>{e(b_)}</li>" for b_ in bullets) + "</ul>")
    out.append("<h2>Selected projects</h2>")
    for tp in [x for x in t.get("projects", []) if x.get("id") in pro][:4] or [dict(id=p_["id"], text=p_["text"]) for p_ in RESUME["projects"]]:
        p_ = pro[tp["id"]]; link = f" · <a href='{p_['url']}'>{e(p_.get('urlText', p_['url']))}</a>" if p_.get("url") else ""
        out.append(f"<p><b>{e(p_['name'])}</b> ({e(p_.get('dates',''))}){link}: {e(tp['text'])}</p>")
    out.append(f"<h2>Skills</h2><p>{e(', '.join(skills))}</p>")
    out.append("<h2>Awards &amp; press</h2><p>" + "; ".join(e(f"{a_['name']}, {a_['org']} ({a_['year']})") for a_ in RESUME["awards"] + RESUME["press"]) + "</p>")
    out.append("<h2>Education &amp; certifications</h2><p>" + "; ".join(e(f"{x['degree']}, {x['school']} ({x['dates']})") for x in RESUME["education"]) + "; " +
               "; ".join(e(f"{c_['name']}, {c_['issuer']} ({c_['year']})") for c_ in RESUME["certifications"]) + "</p></main>")
    (d / "cv.html").write_text("".join(out))
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b_ = p.chromium.launch(); pg = b_.new_page(); pg.goto((d / "cv.html").as_uri())
        pg.pdf(path=str(d / CV_NAME), format="A4", print_background=True); b_.close()
    return d / CV_NAME

# ---------- step 6: claim check ----------
def claim_check(job_id):
    d = PKG / job_id; idx = fact_index(); problems = []
    for need in ("resume.json", "note.md", "claims.json"):
        if not (d / need).exists(): problems.append(f"missing {need}")
    if problems: return False, problems
    claims = json.loads((d / "claims.json").read_text())
    texts = (d / "note.md").read_text() + ("\n" + (d / "email.md").read_text() if (d / "email.md").exists() else "")
    answers = json.loads((d / "answers.json").read_text()) if (d / "answers.json").exists() else {}
    t = json.loads((d / "resume.json").read_text())
    if t.get("summary"): claims.append(dict(t["summary"], where="cv summary"))
    for x in t.get("experience", []):
        if x.get("id") not in {e["id"] for e in RESUME["experience"]}: problems.append(f"cv: unknown experience id {x.get('id')}")
        for b_ in x.get("bullets", []): claims.append(dict(b_, where=f"cv {x.get('id')}"))
    for x in t.get("projects", []): claims.append(dict(text=x.get("text", ""), evidence_ids=x.get("evidence_ids", []), where="cv project"))
    hl = (t.get("headline") or "").lower()
    if re.search(r"\b(senior|staff|principal|head|director|manager)\b", hl): problems.append(f"cv headline claims a title he hasn't held: {t['headline']}")
    cv_text = json.dumps(t)
    for q, a in answers.items():
        if a.get("answer") != "ESCALATE": claims.append(dict(text=a["answer"], evidence_ids=a.get("evidence_ids", []), q=q))
    names = {e["company"].lower() for e in RESUME["experience"]} | {p["name"].lower().split(",")[0] for p in RESUME["projects"] + RESUME["more"]}
    for cl in claims:
        t, ids = cl["text"], cl.get("evidence_ids", [])
        bad = [i for i in ids if i not in idx]
        if bad: problems.append(f"unknown/blocked evidence {bad}: {t[:70]}")
        src = " ".join(idx.get(i, "") for i in ids).lower().replace(",", "")
        for n in [m.group(0) for m in NUM.finditer(t)]:
            core = re.sub(r"[^\d.]", "", n)
            if core and core not in src and not re.fullmatch(r"20\d\d", core): problems.append(f"number '{n.strip()}' not in cited facts: {t[:70]}")
        if any(nm in t.lower() for nm in names) and not ids: problems.append(f"names a company/product without evidence: {t[:70]}")
    for pat in BLOCKED_PHRASES:
        if re.search(pat, texts + cv_text + json.dumps(answers), re.I): problems.append(f"blocked phrase /{pat}/")
    # every sentence with a number in the note/email must be covered by a claim
    covered = " ".join(c["text"] for c in claims)
    for sent in re.split(r"(?<=[.!?])\s+", texts):
        if NUM.search(sent) and sent.strip() and sent.strip()[:40] not in covered and not re.search(r"https?://", sent):
            problems.append(f"uncited sentence with a number: {sent.strip()[:70]}")
    return (not problems), problems

# ---------- Gmail send (step 8, email channel) ----------
def gmail_password():
    pw = secret("GMAIL_APP_PASSWORD", CFG["email"].get("keychain_service", "job-desk-gmail"))
    if not pw: raise SystemExit("No Gmail app password. Set GMAIL_APP_PASSWORD in .env (see SETUP.md).")
    return pw.replace(" ", "")

def send_email(to, subject, body, attachments=()):
    msg = EmailMessage(); msg["From"] = f"{ME.get('full_name', '')} <{CFG['email']['from']}>"; msg["To"] = to; msg["Subject"] = subject
    msg.set_content(body)
    for a in attachments:
        msg.add_attachment(Path(a).read_bytes(), maintype="application", subtype="pdf", filename=Path(a).name)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(CFG["email"]["from"], gmail_password()); s.send_message(msg)
    return msg["Message-ID"]

# ---------- step 9: report ----------
def report(c):
    st = dict(c.execute("select status,count(*) from jobs group by status").fetchall())
    today = date.today().isoformat()
    sent_today = c.execute("select count(*) from events where action in ('submitted','emailed') and at like ?", (today + "%",)).fetchone()[0]
    applied = sum(st.get(k, 0) for k in ("submitted", "acknowledged", "interview", "rejected", "offer", "follow_up"))
    rep = dict(date=today, by_status=st, total=sum(st.values()), eligible=c.execute("select count(*) from jobs where eligibility!='no'").fetchone()[0],
               matched=c.execute("select count(*) from matches").fetchone()[0], qualified_75=c.execute("select count(*) from matches where score>=?", (CFG["min_score"],)).fetchone()[0],
               applied=applied, interviews=st.get("interview", 0), reply_rate=(round(100 * sum(st.get(k, 0) for k in ("acknowledged", "interview", "rejected", "offer")) / applied, 1) if applied else None),
               sent_today=sent_today, caps=CFG["caps"], clean_streak=trust(c))
    return rep

def trust(c):
    """Consecutive approved packages (newest first) with no edits from the candidate."""
    n = 0
    for r in c.execute("select action from events where action in ('approved_clean','approved_edited') order by id desc"):
        if r[0] != "approved_clean": break
        n += 1
    return n
