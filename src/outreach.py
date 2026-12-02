"""Cold outreach: leads → scout → email finder → writer → claim check → you approve → Gmail send → 1 follow-up."""
import json, re, sqlite3, time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
import sys; sys.path.insert(0, str(ROOT / "src"))
import finder, pipeline

def now(): return datetime.now(timezone.utc).isoformat(timespec="seconds")
def db():
    c = sqlite3.connect(ROOT / "data" / "jobs.db"); c.row_factory = sqlite3.Row; return c
def log(c, lid, action, detail="", actor="desk"):
    c.execute("insert into events(job_id,at,actor,action,detail) values(?,?,?,?,?)", ("lead-" + lid, now(), actor, action, detail))

def export_scout(limit):
    c = db(); rows = c.execute("select id,company,signal,signal_url from leads where status='new' order by coalesce(fit_score,0) desc limit ?", (limit,)).fetchall()
    if not rows: return None
    q = ROOT / "data" / "queue"; q.mkdir(exist_ok=True); path = q / f"scout-{int(time.time())}.json"
    path.write_text(json.dumps([dict(lead_id=r["id"], company=r["company"], signal=r["signal"], signal_url=r["signal_url"]) for r in rows], indent=1))
    for r in rows: c.execute("update leads set status='scouting' where id=?", (r["id"],))
    c.commit(); return path

def _resolve(s):
    """Network part for one scouted lead (runs in a thread): returns the DB update."""
    lid = s["lead_id"]
    if not s.get("real", True): return ("dead", lid, s)
    con = (s.get("design_lead") if (s.get("design_lead") or {}).get("name") else None) or s.get("contact") or {}
    name = (con.get("name") or "").split(); dom = (s.get("domain") or "").lower().removeprefix("www.").strip("/")
    res = {}
    with httpx.Client(headers=finder.UA, follow_redirects=True) as cl:
        try:
            if dom and len(name) >= 2:
                res = finder.find2(dom, name[0], name[-1], cl)
                if res.get("confidence") not in ("verified", "pattern"):
                    r1 = finder.find(dom, name[0], name[-1], cl)
                    if r1.get("confidence") in ("verified", "pattern"): res = r1
            if res.get("generic"): con = dict(name="", role="team inbox", source=(res.get("evidence") or [""])[0])
            if res.get("confidence") not in ("verified", "pattern") and dom:
                inbox = finder.company_inbox(dom, cl)
                if inbox: res = inbox; con = dict(name="", role="team inbox", source=inbox["evidence"][0])
        except Exception as e: res = dict(confidence="none", evidence=[str(e)[:80]])
    return ("ok", lid, s, con, res, dom)

def ingest_scout():
    from concurrent.futures import ThreadPoolExecutor
    c = db(); done = ROOT / "data" / "out" / "done"; done.mkdir(parents=True, exist_ok=True); n = 0
    for f in sorted((ROOT / "data" / "out").glob("scout-*.json")):
        items = json.loads(f.read_text())
        with ThreadPoolExecutor(10) as ex:
            for r in ex.map(_resolve, items):
                if r[0] == "dead":
                    c.execute("update leads set status='dead', note=? where id=?", (r[2].get("notes", "not real"), r[1])); c.commit(); continue
                _, lid, s, con, res, dom = r
                good = res.get("confidence") in ("verified", "pattern")
                c.execute("""update leads set domain=?, contact_name=?, contact_role=?, email=?, email_conf=?, email_evidence=?, hook=?, status=?, note=? where id=?""",
                    (dom, con.get("name"), con.get("role"), res.get("email"), res.get("confidence") or "none",
                     json.dumps(dict(finder=res.get("evidence"), contact_source=con.get("source"), hook=s.get("hook"), careers=s.get("careers_url"),
                                     intl=s.get("hires_internationally"), evidence=s.get("evidence"), design_lead=s.get("design_lead"), leak=s.get("leak"), website=s.get("website"))),
                     ((s.get("hook") or {}).get("text") if isinstance(s.get("hook"), dict) else None), "researched" if good else "no_email", s.get("notes"), lid))
                log(c, lid, "scouted", f"{con.get('name')} · {res.get('email')} · {res.get('confidence')}"); c.commit(); n += 1
        f.rename(done / f.name)
    return n

def export_outreach(lid):
    c = db(); l = dict(c.execute("select * from leads where id=?", (lid,)).fetchone())
    d = ROOT / "packages" / f"lead-{lid}"; d.mkdir(parents=True, exist_ok=True)
    l["sources"] = json.loads(l.pop("email_evidence") or "{}")
    (d / "lead.json").write_text(json.dumps(dict(lead=l, allowed_evidence_ids=sorted(pipeline.fact_index()), portfolio=pipeline.PORTFOLIO), indent=1))
    c.execute("update leads set status='drafting' where id=?", (lid,)); c.commit(); return d

def check(lid):
    d = ROOT / "packages" / f"lead-{lid}"; idx = pipeline.fact_index(); probs = []
    if not (d / "email.md").exists() or not (d / "claims.json").exists(): return False, ["missing email.md or claims.json"]
    txt = (d / "email.md").read_text() + "\n" + ((d / "followup.md").read_text() if (d / "followup.md").exists() else "")
    if not re.search(r"^Subject:", txt, re.M): probs.append("no Subject line")
    body_words = len(re.sub(r"^Subject:.*$", "", (d / "email.md").read_text(), flags=re.M).split())
    if body_words > 140: probs.append(f"email too long ({body_words} words)")
    claims = json.loads((d / "claims.json").read_text())
    for cl in claims:
        bad = [i for i in cl.get("evidence_ids", []) if i not in idx]
        if bad: probs.append(f"unknown/blocked evidence {bad}")
        src = " ".join(idx.get(i, "") for i in cl.get("evidence_ids", [])).lower().replace(",", "")
        for m in pipeline.NUM.finditer(cl["text"]):
            core = re.sub(r"[^\d.]", "", m.group(0))
            if core and core not in src and not re.fullmatch(r"20\d\d", core): probs.append(f"number '{m.group(0).strip()}' not in cited facts")
    covered = " ".join(x["text"] for x in claims)
    for sent in re.split(r"(?<=[.!?])\s+|\n", txt):
        st = sent.strip()
        if pipeline.NUM.search(st) and st and not st.startswith(("Subject", "http")) and not (pipeline.PORTFOLIO and pipeline.PORTFOLIO in st) and st[:40] not in covered:
            # numbers about THEM (from the hook) are allowed only if the hook text contains them
            lead = json.loads((d / "lead.json").read_text())["lead"]
            theirs = json.dumps(lead) + ((d / "leak.json").read_text() if (d / "leak.json").exists() else "")
            if not any(re.sub(r"[^\d.]", "", m.group(0)) in theirs for m in pipeline.NUM.finditer(st)):
                probs.append(f"uncited number: {st[:70]}")
    for pat in pipeline.BLOCKED_PHRASES:
        if re.search(pat, txt, re.I): probs.append(f"blocked phrase /{pat}/")
    if not (d / "leak.json").exists(): probs.append("missing leak.json (the research behind the email)")
    for cliche in ("hope this finds you", "came across", "passionate", "synergy", "quick question", "touch base", "reaching out", "love to be considered"):
        if cliche in txt.lower(): probs.append(f"cliché: {cliche}")
    return (not probs), probs

def send(lid, followup=False):
    c = db(); l = c.execute("select * from leads where id=?", (lid,)).fetchone()
    need = "sent" if followup else "approved"
    if l["status"] != need: sys.exit(f"lead status is {l['status']}, need {need}")
    if l["email_conf"] not in ("verified", "pattern"): sys.exit("email not verified: never send to a guess")
    cap = pipeline.CFG["caps"]["emails"]; today = datetime.now(timezone.utc).date().isoformat()
    sent = c.execute("select count(*) from events where action in ('emailed','outreach_sent','followup_sent') and at like ?", (today + "%",)).fetchone()[0]
    if sent >= cap: sys.exit(f"daily email cap reached ({cap})")
    d = ROOT / "packages" / f"lead-{lid}"
    if followup:
        subj = "Re: " + re.search(r"^Subject:\s*(.+)$", (d / "email.md").read_text(), re.M).group(1); body = (d / "followup.md").read_text().strip()
    else:
        txt = (d / "email.md").read_text(); subj = re.search(r"^Subject:\s*(.+)$", txt, re.M).group(1); body = re.sub(r"^Subject:.*\n+", "", txt, flags=re.M).strip()
    mid = pipeline.send_email(l["email"], subj, body)
    c.execute("update leads set status=?, last_touch=? where id=?", ("followed_up" if followup else "sent", now(), lid))
    log(c, lid, "followup_sent" if followup else "outreach_sent", f"{l['email']} {mid}"); c.commit(); return l["email"]

def due_followups(days=5):
    c = db(); cut = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return [r["id"] for r in c.execute("select id from leads where status='sent' and last_touch < ?", (cut,))]

def check_replies():
    """Read-only IMAP: mark any lead whose contact (or their domain) has emailed you since we wrote. Never auto-replies."""
    import imaplib, email as em
    c = db(); hits = []
    m = imaplib.IMAP4_SSL("imap.gmail.com"); m.login(pipeline.CFG["email"]["from"], pipeline.gmail_password()); m.select("INBOX", readonly=True)
    for l in c.execute("select id,email,domain,last_touch,company from leads where status in ('sent','followed_up')").fetchall():
        since = datetime.fromisoformat(l["last_touch"]).strftime("%d-%b-%Y")
        for who in filter(None, [l["email"], "@" + (l["domain"] or "")]):
            typ, data = m.search(None, f'(FROM "{who}" SINCE {since})')
            if data and data[0].split():
                c.execute("update leads set status='replied' where id=?", (l["id"],)); log(c, l["id"], "replied", who); hits.append(l["company"]); break
    m.logout(); c.commit(); return hits

def run_followups():
    hits = check_replies(); sent = []
    for lid in due_followups():
        try: sent.append(send(lid, followup=True))
        except SystemExit as e: print("skip", lid, e)
    return hits, sent

def run_daily(spacing=120):
    """Hands-off daily run: replies → follow-ups → new emails that PASS the fact check, up to the daily cap."""
    if (ROOT / "data" / "PAUSE").exists(): print("PAUSED"); return
    hits, fu = run_followups(); sent = []
    c = db()
    for r in c.execute("select id from leads where status in ('awaiting_approval','approved') order by (contact_name!='') desc, coalesce(fit_score,0) desc").fetchall():
        ok, probs = check(r["id"])
        if not ok:
            c.execute("update leads set status='blocked', note=? where id=?", ("; ".join(probs)[:300], r["id"])); c.commit(); continue
        c.execute("update leads set status='approved' where id=?", (r["id"],)); log(c, r["id"], "auto_approved", "fact check PASS"); c.commit()
        try: sent.append(send(r["id"]))
        except SystemExit as e:
            print("stop:", e); break
        time.sleep(spacing)
    print(now(), "| replies:", hits, "| follow-ups:", fu, "| new sent:", len(sent), sent)

if __name__ == "__main__":
    run_daily()


def refind(limit=200):
    """Re-run our pattern database on every named contact whose email is still a guess."""
    from concurrent.futures import ThreadPoolExecutor
    c = db(); rows = [dict(r) for r in c.execute("select id,company,domain,contact_name from leads where status='no_email' and coalesce(contact_name,'')!='' and coalesce(domain,'')!='' limit ?", (limit,))]
    def one(r):
        parts = r["contact_name"].split()
        with httpx.Client(headers=finder.UA, follow_redirects=True) as cl:
            return r, finder.find2(r["domain"], parts[0], parts[-1], cl) if len(parts) >= 2 else dict(confidence="none", email=None, evidence=["one-word name"])
    out = []
    with ThreadPoolExecutor(8) as ex:
        for r, res in ex.map(one, rows):
            good = res["confidence"] in ("verified", "pattern")
            c.execute("update leads set email=?, email_conf=?, status=? where id=?", (res.get("email"), res["confidence"], "researched" if good else "no_email", r["id"]))
            log(c, r["id"], "refind", f"{res.get('email')} {res['confidence']} {res['evidence'][0]}"); c.commit()
            out.append((r["company"], r["contact_name"], res.get("email"), res["confidence"], res["evidence"][0]))
    return out
