"""HN 'Who is hiring?' → outreach leads. Posts are written by the company; emails in them are published = verified."""
import html, json, re, sqlite3, hashlib, sys
from datetime import datetime
import httpx
ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
DESIGN = re.compile(r"\b(product designers?|ux designers?|ui/ux designers?|ui designers?|design engineers?|brand designers?|visual designers?|founding designers?|designers?)\b", re.I)
EMAIL = re.compile(r"[a-zA-Z0-9._%+-]+(?:@|\s*\[at\]\s*|\s*\(at\)\s*)[a-zA-Z0-9-]+(?:(?:\.|\s*\[dot\]\s*|\s*\(dot\)\s*)[a-zA-Z0-9-]+)*(?:\.|\s*\[dot\]\s*|\s*\(dot\)\s*)[a-z]{2,}", re.I)
def clean_email(e):
    e = re.sub(r"\s*(\[at\]|\(at\))\s*", "@", e, flags=re.I); e = re.sub(r"\s*(\[dot\]|\(dot\))\s*", ".", e, flags=re.I)
    return e.replace(" ", "").lower().strip(".")
def run(story_ids):
    c = sqlite3.connect(ROOT / "data" / "jobs.db"); have = {r[0].lower() for r in c.execute("select company from leads")}; added = []
    for sid in story_ids:
        d = None
        for attempt in range(4):
            try:
                d = httpx.get(f"https://hn.algolia.com/api/v1/items/{sid}", timeout=60).json(); break
            except Exception:
                __import__("time").sleep(8 * (attempt + 1))
        if not d: print("skip thread", sid, file=sys.stderr); continue
        for k in d.get("children", []):
            t = html.unescape(re.sub(r"<p>", "\n", k.get("text") or "")); t = re.sub(r"<[^>]+>", " ", t)
            if not DESIGN.search(t): continue
            head = t.strip().split("\n")[0]; company = re.split(r"\s*[|(–—-]\s*", head)[0].strip()[:60]
            if not company or company.lower() in have: continue
            emails = sorted({clean_email(e) for e in EMAIL.findall(t)})
            emails = [e for e in emails if re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", e)]
            remote = bool(re.search(r"\bremote\b", head + t[:400], re.I))
            role = (DESIGN.search(t).group(0)).title()
            lid = hashlib.sha1(("hn:" + company.lower()).encode()).hexdigest()[:12]
            dom = emails[0].split("@")[1] if emails else None
            status = "researched" if emails else "new"
            c.execute("""insert or ignore into leads(id,company,domain,signal,signal_url,eligibility,email,email_conf,email_evidence,contact_name,contact_role,status,first_seen,note)
                values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (lid, company, dom, f"hiring: {role} (HN Who is hiring, {d.get('title','')[-15:-1]})", f"https://news.ycombinator.com/item?id={k['id']}",
                 "global" if remote else "unknown", emails[0] if emails else None, "verified" if emails else None,
                 json.dumps(dict(finder=["published in their own HN hiring post"], post=t[:1500])), "", "hiring contact from their post" if emails else None,
                 status, datetime.now().isoformat(), head[:200]))
            have.add(company.lower()); added.append((company, emails[0] if emails else "-", "remote" if remote else ""))
        c.commit()
    c.commit(); return added
if __name__ == "__main__":
    for a in run(sys.argv[1:]): print(" · ".join(a))
