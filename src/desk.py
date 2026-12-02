#!/usr/bin/env python3
"""Job Desk CLI: the deterministic half of the job engine.

    desk.py fetch                    pull every source, dedupe, filter, rule-based eligibility
    desk.py status                   funnel counts
    desk.py export-match --limit 40  write data/queue/match-<n>.json for the job-matcher agent
    desk.py ingest-matches           load data/out/match-*.json (validated) into the DB
    desk.py top [--n 20]             best matches
    desk.py set-status <id> <status> [--note ...]
"""
import argparse, hashlib, html, json, re, sqlite3, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path

import httpx, yaml

ROOT = Path(__file__).resolve().parent.parent
CFG = yaml.safe_load((ROOT / "config" / "config.yaml").read_text())
HOME = CFG.get("home") or {}
HOME_COUNTRY = HOME.get("country", "")
HOME_ISO = HOME.get("iso2", "")
HOME_WORDS = [re.escape(w) for w in [HOME_COUNTRY, HOME.get("city", "")] + (HOME.get("also_ok") or []) if w]
DATA = ROOT / "data"
DB = DATA / "jobs.db"
UA = {"User-Agent": "job-desk/0.1 (personal job search)"}
MAX_AGE_DAYS = 21

SCHEMA = """
create table if not exists jobs(
  id text primary key, hash text unique, source text, source_url text, company text, title text,
  location text, remote_scope text, eligibility text, eligibility_reason text,
  salary text, posted_at text, apply_url text, apply_method text, description text,
  status text default 'discovered', first_seen text, last_seen text, note text, pay_min int, pay_max int);
create table if not exists matches(
  job_id text primary key, score int, eligible text, recommendation text, confidence text,
  hook text, data text, at text);
create table if not exists events(id integer primary key, job_id text, at text, actor text, action text, detail text);
create table if not exists companies(ats text, token text, status text, found_via text, primary key(ats, token));
create table if not exists company_names(name text primary key, ats text, token text, tried_at text);
create table if not exists leads(id text primary key, company text, domain text, signal text, signal_url text, eligibility text,
  fit_score int, contact_name text, contact_role text, email text, email_conf text, email_evidence text, hook text,
  status text default 'new', first_seen text, last_touch text, note text);
"""

def db():
    DATA.mkdir(exist_ok=True)
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c

def now(): return datetime.now(timezone.utc).isoformat(timespec="seconds")

def log(c, job_id, action, detail="", actor="desk"):
    c.execute("insert into events(job_id,at,actor,action,detail) values(?,?,?,?,?)", (job_id, now(), actor, action, detail))

def strip_html(s):
    s = re.sub(r"<(br|/p|/li|/h\d)[^>]*>", "\n", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"[ \t]+", " ", html.unescape(s)).strip()

# ---------- filters ----------
TITLE_OK = re.compile(r"\b(designer|ux|ui|user experience|design system|product design|interaction design|visual design|brand design|design engineer|design lead)\b", re.I)
TITLE_NO = re.compile(r"\b(interior|fashion|instructional|mechanical|hardware|industrial|landscape|civil|electrical|circuit|textile|jewel|floral|kitchen|architect(ural)?|apparel|packaging|print|motion graphics|3d artist|game designer|level designer|sound|narrative|director|vp|vice president|head of|chief|intern(ship)?)\b", re.I)

OK_LOC = re.compile(r"\b(worldwide|anywhere|anywhere in the world|global(ly)?|all countries|any country|work from anywhere" + "".join("|" + w for w in HOME_WORDS) + r")\b", re.I)
JD_NO = re.compile(r"(must (be|reside|live)[^.]{0,40}\b(in|within) (the )?(us|u\.s\.|united states|uk|united kingdom|canada|eu|europe)|authori[sz]ed to work in the (us|u\.s\.|united states|uk|united kingdom)|(us|u\.s\.) (citizens?|residents?) only)", re.I)
BLANK_LOC = re.compile(r"^(remote|fully remote|100% remote|remote first|distributed|n/?a|any|tbd|none|no location)?$", re.I)

SPONSOR = re.compile(r"(visa sponsorship (is )?(available|provided|offered|possible)|(we|will|can) sponsor|sponsorship (is )?available|relocation (support|assistance|package|bonus|stipend)|help (you )?relocate|relocation (is )?(provided|offered|available))", re.I)
NO_SPONSOR = re.compile(r"(no|not|unable to|cannot|can't|won't|will not)[^.]{0,30}sponsor", re.I)
CONTRACT_INTL = re.compile(r"(contract|contractor|freelance)[^.]{0,80}(international|worldwide|any (country|location)|global|outside the (us|uk))", re.I)

def eligibility(loc, scope, desc):
    text = f"{loc or ''} | {scope or ''}"
    desc = desc or ""
    if JD_NO.search(desc): return "no", "JD: " + JD_NO.search(desc).group(0)[:80]
    if text.count(",") > 10:  # explicit country list (Himalayas)
        return ("yes", f"country list includes {HOME_COUNTRY}") if HOME_COUNTRY and re.search(r"\b" + re.escape(HOME_COUNTRY) + r"\b", text, re.I) else ("no", f"country list without {HOME_COUNTRY}")
    m = OK_LOC.search(text)
    if m: return "yes", m.group(0)
    if SPONSOR.search(desc) and not NO_SPONSOR.search(desc): return "global", "JD: " + SPONSOR.search(desc).group(0)[:60]
    if CONTRACT_INTL.search(desc): return "global", "international contract"
    norm = re.sub(r"[\s|,;()\-/]+", " ", text).strip()
    norm = re.sub(r"\b(remote|hybrid|onsite|on-site|in-office|office)\b", lambda x: x.group(0), norm, flags=re.I)
    if all(BLANK_LOC.match(part.strip()) for part in re.split(r"[|,;]", text)):
        return "global", "remote, no region stated"
    if re.search(r"\bremote\b", text, re.I): return "global", "remote, region-restricted: " + (loc or scope or "")[:50]
    if re.search(r"\bhybrid\b", text, re.I) and SPONSOR.search(desc): return "global", "hybrid + relocation"
    return "no", "on-site: " + (loc or scope or "")[:60]

HW = re.compile(r"\b(silicon|rtl|asic|fpga|data ?center|chip|compensation|mechanical|hardware|physical engineering|network)\b", re.I)
def title_ok(t):
    if not t or not TITLE_OK.search(t) or TITLE_NO.search(t) or HW.search(t): return False
    if re.search(r"\b(engineer|developer)\b", t, re.I) and not re.search(r"\bdesign engineer\b", t, re.I): return False
    return True

def pay_floor():
    return (yaml.safe_load((ROOT / "config" / "config.yaml").read_text()).get("target_pay") or {}).get("min_usd_year")

def apply_pay_gate(c):
    floor = pay_floor()
    if not floor: return 0
    n = c.execute("update jobs set status='underpaid' where status in ('discovered','qualified') and ((pay_max is not null and pay_max < ?) or title like '%unpaid%' or title like '%volunteer%')", (floor,)).rowcount
    c.execute("update jobs set status='discovered' where status='underpaid' and (pay_max is null or pay_max >= ?) and title not like '%unpaid%' and title not like '%volunteer%'", (floor,))
    c.commit(); return n

def set_pay(args):
    p = ROOT / "config" / "config.yaml"; cfg = yaml.safe_load(p.read_text())
    cfg["target_pay"] = dict(min_usd_year=args.min, note=args.note or "", set_at=now())
    p.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True))
    print(f"target pay floor: ${args.min:,}/yr · held back as underpaid: {apply_pay_gate(db())}")

def reclassify(args):
    c = db(); ch = 0
    for r in c.execute("select id,title,location,remote_scope,description,eligibility,status from jobs").fetchall():
        if not title_ok(r["title"]):
            c.execute("update jobs set status='filtered' where id=?", (r["id"],)); ch += 1; continue
        el, why = eligibility(r["location"], r["remote_scope"], r["description"])
        sal = c.execute("select salary from jobs where id=?", (r["id"],)).fetchone()[0]
        pmin, pmax = salary_usd(sal); c.execute("update jobs set pay_min=?, pay_max=? where id=?", (pmin, pmax, r["id"]))
        st = r["status"] if r["status"] not in ("discovered", "ineligible", "filtered") else ("ineligible" if el == "no" else "discovered")
        c.execute("update jobs set eligibility=?, eligibility_reason=?, status=? where id=?", (el, why, st, r["id"]))
    c.commit(); print(f"reclassified (filtered {ch}) · underpaid {apply_pay_gate(c)}")

FX = {"usd": 1, "$": 1, "eur": 1.08, "€": 1.08, "gbp": 1.27, "£": 1.27, "cad": 0.73, "aud": 0.66, "ngn": 0.00065, "₦": 0.00065}  # rough, for filtering only
def salary_usd(text):
    """'160000-250000 USD', '$120k – $150k', '€60K'… → (min, max) USD/yr, or (None, None)."""
    if not text: return None, None
    t = str(text).lower().replace(",", "")
    cur = next((k for k in FX if k in t), "usd")
    nums = [float(n) * (1000 if k else 1) for n, k in re.findall(r"(\d+(?:\.\d+)?)\s*(k)?\b", t)]
    nums = [n for n in nums if n >= 1000]
    if not nums: return None, None
    mult = 12 if re.search(r"month|/mo|per mo|monthly", t) else (2080 if re.search(r"hour|/hr|hourly", t) else 1)
    lo, hi = min(nums) * mult * FX[cur], max(nums) * mult * FX[cur]
    return int(lo), int(hi)

def ats_of(url):
    m = re.search(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)", url or "")
    if m: return "greenhouse", m.group(1)
    m = re.search(r"jobs\.(?:eu\.)?lever\.co/([\w-]+)", url or "")
    if m: return "lever", m.group(1)
    m = re.search(r"jobs\.ashbyhq\.com/([\w.%-]+)", url or "")
    if m: return "ashby", m.group(1)
    m = re.search(r"apply\.workable\.com/([\w-]+)", url or "")
    if m and m.group(1) not in ("api", "j"): return "workable", m.group(1)
    m = re.search(r"https?://([\w-]+)\.recruitee\.com", url or "")
    if m: return "recruitee", m.group(1)
    m = re.search(r"(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)", url or "")
    if m: return "smartrecruiters", m.group(1)
    if re.search(r"myworkdayjobs|workday", url or "", re.I): return "workday", None
    if url and url.startswith("mailto:"): return "email", None
    return "other", None

# ---------- sources ----------
def get(client, url, **kw):
    r = client.get(url, timeout=25, **kw)
    r.raise_for_status()
    return r.json()

def src_remotive(cl):
    out = []
    for cat in ("design", "product"):
        for j in get(cl, f"https://remotive.com/api/remote-jobs?category={cat}").get("jobs", []):
            out.append(dict(source="remotive", source_url=j["url"], company=j["company_name"], title=j["title"],
                location=j.get("candidate_required_location"), remote_scope=j.get("candidate_required_location"),
                salary=j.get("salary"), posted_at=j.get("publication_date"), apply_url=j["url"], description=strip_html(j.get("description"))))
    return out

def src_himalayas(cl):
    out, seen = [], set()
    for q in ("designer", "product designer", "ux", "ui designer", "brand designer", "web designer", "design engineer", "freelance designer", "contract designer"):
        for flt in (([{"country": HOME_ISO}] if HOME_ISO else []) + [{"worldwide": "true"}]):
            for page in range(1, 6):
                d = get(cl, "https://himalayas.app/jobs/api/search", params={"q": q, "page": page, **flt})
                jobs = d.get("jobs", [])
                for j in jobs:
                    k = j.get("guid") or j.get("applicationLink")
                    if k in seen: continue
                    seen.add(k)
                    restr = j.get("locationRestrictions") or []
                    names = [r if isinstance(r, str) else r.get("name", "") for r in restr]
                    scope = "Worldwide" if not names else (f"{HOME_COUNTRY} (listed)" if HOME_COUNTRY in names else ", ".join(names))
                    out.append(dict(source="himalayas", source_url=j.get("applicationLink") or j.get("guid"), company=j.get("companyName"),
                        title=j.get("title"), location=scope, remote_scope=scope,
                        salary=(f"{j.get('minSalary')}-{j.get('maxSalary')} {j.get('currency','')}" if j.get("minSalary") else None),
                        posted_at=(datetime.fromtimestamp(j["pubDate"], timezone.utc).isoformat() if isinstance(j.get("pubDate"), (int, float)) else j.get("pubDate")),
                        apply_url=j.get("applicationLink"), description=strip_html(j.get("description") or j.get("excerpt"))))
                if len(jobs) < 20: break
    return out

def src_wwr(cl):
    import xml.etree.ElementTree as ET
    out = []
    for feed in ("remote-design-jobs", "remote-product-jobs"):
        r = cl.get(f"https://weworkremotely.com/categories/{feed}.rss", timeout=25); r.raise_for_status()
        for it in ET.fromstring(r.content).iter("item"):
            t = it.findtext("title") or ""
            comp, _, title = t.partition(": ")
            region = " ".join(filter(None, [it.findtext("region"), it.findtext("country")]))
            out.append(dict(source="wwr", source_url=it.findtext("link"), company=comp, title=title or t, location=region, remote_scope=region,
                salary=None, posted_at=None, apply_url=it.findtext("link"), description=strip_html(it.findtext("description"))))
    return out

def src_workingnomads(cl):
    return [dict(source="workingnomads", source_url=j["url"], company=j.get("company_name"), title=j.get("title"), location=j.get("location"),
        remote_scope=j.get("location"), salary=None, posted_at=j.get("pub_date"), apply_url=j["url"], description=strip_html(j.get("description")))
        for j in get(cl, "https://www.workingnomads.com/api/exposed_jobs/")]

def src_remoteok(cl):
    out = []
    for j in get(cl, "https://remoteok.com/api?tag=design")[1:]:
        out.append(dict(source="remoteok", source_url=j.get("url"), company=j.get("company"), title=j.get("position"),
            location=j.get("location") or "", remote_scope=j.get("location") or "",
            salary=(f"{j.get('salary_min')}-{j.get('salary_max')} USD" if j.get("salary_min") else None),
            posted_at=j.get("date"), apply_url=j.get("apply_url") or j.get("url"), description=strip_html(j.get("description"))))
    return out

def src_jobicy(cl):
    out = []
    for tag in ("designer",):
        for j in get(cl, "https://jobicy.com/api/v2/remote-jobs", params={"count": 50, "tag": tag}).get("jobs", []):
            out.append(dict(source="jobicy", source_url=j.get("url"), company=j.get("companyName"), title=html.unescape(j.get("jobTitle", "")),
                location=j.get("jobGeo"), remote_scope=j.get("jobGeo"), salary=None, posted_at=j.get("pubDate"),
                apply_url=j.get("url"), description=strip_html(j.get("jobDescription") or j.get("jobExcerpt"))))
    return out

def ats_jobs(cl, ats, token):
    if ats == "greenhouse":
        d = get(cl, f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true")
        return [dict(source="greenhouse", source_url=j["absolute_url"], company=token, title=j["title"],
            location=(j.get("location") or {}).get("name"), remote_scope=(j.get("location") or {}).get("name"), salary=None,
            posted_at=j.get("updated_at"), apply_url=j["absolute_url"], description=strip_html(j.get("content"))) for j in d.get("jobs", [])]
    if ats == "lever":
        d = get(cl, f"https://api.lever.co/v0/postings/{token}?mode=json")
        return [dict(source="lever", source_url=j["hostedUrl"], company=token, title=j["text"],
            location=(j.get("categories") or {}).get("location"), remote_scope=f"{(j.get('categories') or {}).get('location','')} {j.get('workplaceType','')}",
            salary=None, posted_at=datetime.fromtimestamp(j["createdAt"] / 1000, timezone.utc).isoformat() if j.get("createdAt") else None,
            apply_url=j.get("applyUrl") or j["hostedUrl"], description=j.get("descriptionPlain") or strip_html(j.get("description"))) for j in d]
    if ats == "ashby":
        d = get(cl, f"https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true")
        return [dict(source="ashby", source_url=j["jobUrl"], company=token, title=j["title"],
            location=j.get("location"), remote_scope=" ".join(filter(None, [j.get("location"), "Remote" if j.get("isRemote") else "", " ".join(a.get("location","") for a in j.get("secondaryLocations") or [])])),
            salary=((j.get("compensation") or {}).get("compensationTierSummary")), posted_at=j.get("publishedAt"),
            apply_url=j.get("applyUrl") or j["jobUrl"], description=j.get("descriptionPlain") or strip_html(j.get("descriptionHtml"))) for j in d.get("jobs", [])]
    if ats == "workable":
        d = get(cl, f"https://apply.workable.com/api/v1/widget/accounts/{token}?details=true")
        return [dict(source="workable", source_url=j.get("url"), company=d.get("name") or token, title=j["title"],
            location=", ".join(filter(None, [j.get("city"), j.get("country")])), remote_scope=("Remote " if j.get("telecommuting") else "") + ", ".join(filter(None, [j.get("city"), j.get("country")])),
            salary=None, posted_at=j.get("published_on"), apply_url=j.get("application_url") or j.get("url"), description=strip_html(j.get("description"))) for j in d.get("jobs", [])]
    if ats == "recruitee":
        d = get(cl, f"https://{token}.recruitee.com/api/offers/")
        return [dict(source="recruitee", source_url=j.get("careers_url"), company=j.get("company_name") or token, title=j["title"],
            location=j.get("location"), remote_scope=("Remote " if j.get("remote") else "") + (j.get("location") or ""), salary=None,
            posted_at=j.get("published_at"), apply_url=j.get("careers_apply_url") or j.get("careers_url"), description=strip_html(j.get("description"))) for j in d.get("offers", [])]
    if ats == "smartrecruiters":
        d = get(cl, f"https://api.smartrecruiters.com/v1/companies/{token}/postings?limit=100")
        return [dict(source="smartrecruiters", source_url=f"https://jobs.smartrecruiters.com/{token}/{j['id']}", company=(j.get("company") or {}).get("name") or token, title=j["name"],
            location=", ".join(filter(None, [(j.get("location") or {}).get("city"), (j.get("location") or {}).get("country")])),
            remote_scope=("Remote " if (j.get("location") or {}).get("remote") else "") + ((j.get("location") or {}).get("country") or ""), salary=None,
            posted_at=j.get("releasedDate"), apply_url=f"https://jobs.smartrecruiters.com/{token}/{j['id']}", description="") for j in d.get("content", [])]
    return []

ATS_KINDS = ("greenhouse", "lever", "ashby", "workable", "recruitee", "smartrecruiters")
def name_tokens(company):
    base = re.sub(r"[^a-z0-9 ]", "", re.split(r",| s\.a\.| inc\b| ltd\b| llc\b| gmbh\b| oü\b", (company or "").lower())[0]).strip()
    return [t for t in dict.fromkeys([base.replace(" ", ""), base.replace(" ", "-"), base.split(" ")[0] if base else ""]) if len(t) > 1]

def resolve_company(cl, c, company):
    """Board listing → the company's own careers board. Cached per company name."""
    hit = c.execute("select ats,token,tried_at from company_names where name=?", (company,)).fetchone()
    if hit: return (hit["ats"], hit["token"]) if hit["token"] else (None, None)
    for tok in name_tokens(company):
        for ats in ATS_KINDS:
            try:
                if ats_jobs(cl, ats, tok) is not None:
                    c.execute("insert or replace into company_names values(?,?,?,?)", (company, ats, tok, now())); return ats, tok
            except Exception: pass
    c.execute("insert or replace into company_names values(?,?,?,?)", (company, None, None, now())); return None, None

def fetch(args):
    c = db()
    seeds = yaml.safe_load((ROOT / "config" / "companies.yaml").read_text())
    for ats, toks in seeds.items():
        for t in toks or []:
            c.execute("insert or ignore into companies values(?,?,?,?)", (ats, t, "seed", "companies.yaml"))
    raw, errors, board = [], [], []
    with httpx.Client(headers=UA, follow_redirects=True) as cl:
        for name, fn in [("remotive", src_remotive), ("himalayas", src_himalayas), ("remoteok", src_remoteok), ("jobicy", src_jobicy), ("wwr", src_wwr), ("workingnomads", src_workingnomads)]:
            try:
                got = fn(cl); board += got; print(f"  {name:10} {len(got):5}  (discovery only)")
            except Exception as e:
                errors.append(f"{name}: {e}"); print(f"  {name:10} ERROR {str(e)[:90]}")
        # job boards = discovery only: find who is hiring a designer, then go to THAT company's own careers board
        hiring = {}
        for j in board:
            if title_ok(j.get("title")) and j.get("company"): hiring.setdefault(j["company"], j)
        resolved = leads_new = 0
        def res(item):
            comp, j = item
            ats, tok = ats_of(j.get("apply_url"))
            return comp, j, (ats, tok) if tok else (None, None)
        items = list(map(res, hiring.items()))
        todo = [comp for comp, j, (a_, t_) in items if not t_ and not c.execute("select 1 from company_names where name=?", (comp,)).fetchone()]
        import difflib
        def probe(comp):
            want = hiring[comp]["title"]
            for tok in name_tokens(comp):
                for ats in ATS_KINDS:
                    try:
                        titles = [x["title"] for x in ats_jobs(cl, ats, tok)]
                        if titles and difflib.get_close_matches(want, titles, n=1, cutoff=0.6): return comp, ats, tok
                    except Exception: pass
            return comp, None, None
        with ThreadPoolExecutor(12) as ex:
            for comp, a_, t_ in ex.map(probe, todo):
                c.execute("insert or replace into company_names values(?,?,?,?)", (comp, a_, t_, now()))
        for comp, j, (ats, tok) in items:
            if not tok:
                hit = c.execute("select ats,token from company_names where name=?", (comp,)).fetchone()
                ats, tok = (hit["ats"], hit["token"]) if hit else (None, None)
            if tok:
                c.execute("insert or ignore into companies values(?,?,?,?)", (ats, tok, "learned", j["source"])); resolved += 1
            else:
                el, _ = eligibility(j.get("location"), j.get("remote_scope"), j.get("description"))
                lid = hashlib.sha1(comp.lower().encode()).hexdigest()[:12]
                if el != "no" and not c.execute("select 1 from leads where id=?", (lid,)).fetchone():
                    c.execute("insert into leads(id,company,signal,signal_url,eligibility,status,first_seen) values(?,?,?,?,?,?,?)",
                              (lid, comp, f"hiring: {j['title']} ({j['source']})", j.get("source_url"), el, "new", now())); leads_new += 1
        c.commit()
        print(f"  hiring companies {len(hiring)} · own careers board found {resolved} · new outreach leads {leads_new}")
        comps = [(r["ats"], r["token"]) for r in c.execute(f"select ats,token from companies where status!='dead' and ats in {ATS_KINDS}")]
        def one(at):
            try: return at, ats_jobs(cl, *at), None
            except Exception as e: return at, [], str(e)
        n_ats = 0
        with ThreadPoolExecutor(8) as ex:
            for (ats, tok), jobs, err in ex.map(one, comps):
                if err and ("404" in err or "Not Found" in err):
                    c.execute("update companies set status='dead' where ats=? and token=?", (ats, tok))
                elif err: errors.append(f"{ats}/{tok}: {err[:80]}")
                else:
                    c.execute("update companies set status='live' where ats=? and token=?", (ats, tok))
                    raw += jobs; n_ats += len(jobs)
        print(f"  ats boards {len(comps)} companies, {n_ats} postings")
    cutoff = datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)
    stats = dict(raw=len(raw), title=0, fresh=0, new=0, seen=0, yes=0, globl=0, unclear=0, no=0)
    for j in raw:
        if not title_ok(j.get("title")): continue
        stats["title"] += 1
        p = j.get("posted_at")
        try:
            # a posting still listed on the company's own board is open, whatever its date
            if j["source"] not in ATS_KINDS and p and datetime.fromisoformat(str(p).replace("Z", "+00:00")).astimezone(timezone.utc) < cutoff: continue
        except Exception: pass
        stats["fresh"] += 1
        key = re.sub(r"\W+", " ", f"{j['company']} {j['title']}".lower()).strip()
        h = hashlib.sha1(key.encode()).hexdigest()[:16]
        if c.execute("select 1 from jobs where hash=?", (h,)).fetchone():
            c.execute("update jobs set last_seen=? where hash=?", (now(), h)); stats["seen"] += 1; continue
        el, why = eligibility(j.get("location"), j.get("remote_scope"), j.get("description"))
        stats["globl" if el == "global" else el] += 1; stats["new"] += 1
        ats, _ = ats_of(j.get("apply_url"))
        pmin, pmax = salary_usd(j.get("salary"))
        c.execute("""insert into jobs(id,hash,source,source_url,company,title,location,remote_scope,eligibility,eligibility_reason,
            salary,posted_at,apply_url,apply_method,description,status,first_seen,last_seen) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (h, h, j["source"], j.get("source_url"), j["company"], j["title"], j.get("location"), j.get("remote_scope"), el, why,
             j.get("salary"), p, j.get("apply_url"), ats, (j.get("description") or "")[:12000],
             "discovered" if el != "no" else "ineligible", now(), now()))
        c.execute("update jobs set pay_min=?, pay_max=? where id=?", (pmin, pmax, h))
        log(c, h, "discovered", f"{j['source']} · {el}")
    c.commit(); stats["underpaid"] = apply_pay_gate(c)
    print("\nfunnel: " + " · ".join(f"{k} {v}" for k, v in stats.items()))
    if errors: print("errors:\n  " + "\n  ".join(errors[:15]))
    (DATA / "last_fetch.json").write_text(json.dumps(dict(at=now(), **stats, errors=errors), indent=1))

# ---------- matcher handoff ----------
def export_match(args):
    c = db(); q = DATA / "queue"; q.mkdir(exist_ok=True)
    rows = c.execute("select id,title,company,location,remote_scope,eligibility,salary,description from jobs where status='discovered' and eligibility!='no' order by eligibility='yes' desc, (pay_max is not null) desc, first_seen desc limit ?", (args.limit,)).fetchall()
    if not rows: print("nothing to match"); return
    n = int(time.time())
    batch = [dict(job_id=r["id"], title=r["title"], company=r["company"], location=r["location"], remote_scope=r["remote_scope"], rule_eligibility=r["eligibility"], salary=r["salary"], description=(r["description"] or "")[:3500]) for r in rows]
    path = q / f"match-{n}.json"; path.write_text(json.dumps(batch, indent=1))
    for r in rows: c.execute("update jobs set status='matching' where id=?", (r["id"],))
    c.commit(); print(path)

REQ = {"job_id", "eligible", "score", "recommendation", "evidence_ids"}
def ingest_matches(args):
    c = db(); prof = yaml.safe_load((ROOT / "profile" / "profile.yaml").read_text())
    ids = set()
    for sec in ("experience", "metrics"): ids |= {x["id"] for x in prof.get(sec, []) if x.get("status") != "blocked"}
    ids |= set(_pl().fact_index())
    blocked = {x["id"] for x in prof.get("metrics", []) if x.get("status") == "blocked"}
    done = DATA / "out" / "done"; done.mkdir(parents=True, exist_ok=True)
    n = bad = 0
    for f in sorted((DATA / "out").glob("match-*.json")):
        for m in json.loads(f.read_text()):
            miss = REQ - m.keys()
            badids = [e for e in m.get("evidence_ids", []) if e in blocked or (e not in ids and not any(e.startswith(p) for p in ids))]
            if miss or badids:
                bad += 1; print(f"  reject {m.get('job_id')}: missing {miss or ''} bad ids {badids or ''}"); continue
            min_s = yaml.safe_load((ROOT / "config" / "config.yaml").read_text())["min_score"]
            status = "qualified" if (m["eligible"] != "no" and int(m["score"]) >= min_s) else "skipped"
            c.execute("insert or replace into matches values(?,?,?,?,?,?,?,?)", (m["job_id"], int(m["score"]), m["eligible"], m["recommendation"], m.get("confidence"), m.get("hook"), json.dumps(m), now()))
            c.execute("update jobs set status=? where id=?", (status, m["job_id"])); log(c, m["job_id"], "matched", f"{m['score']} {m['recommendation']}", "job-matcher"); n += 1
        f.rename(done / f.name)
    c.execute("update jobs set status='discovered' where status='matching' and id not in (select job_id from matches)")
    apply_pay_gate(c)
    c.commit(); print(f"ingested {n}, rejected {bad}")

def top(args):
    c = db()
    for r in c.execute("select j.id,m.score,m.recommendation,j.company,j.title,j.location,m.hook from matches m join jobs j on j.id=m.job_id where m.recommendation!='skip' order by m.score desc limit ?", (args.n,)):
        print(f"{r['score']:3} {r['recommendation']:6} {r['company'][:22]:22} {r['title'][:40]:40} [{(r['location'] or '')[:20]}] {r['id']}\n      {r['hook'] or ''}")

def status(args):
    c = db()
    print("jobs by status:", dict(c.execute("select status,count(*) from jobs group by status").fetchall()))
    print("eligibility:   ", dict(c.execute("select eligibility,count(*) from jobs group by eligibility").fetchall()))
    print("by source:     ", dict(c.execute("select source,count(*) from jobs where eligibility!='no' group by source").fetchall()))
    print("companies:     ", dict(c.execute("select status,count(*) from companies group by status").fetchall()))

def set_status(args):
    c = db(); c.execute("update jobs set status=?, note=? where id=?", (args.status, args.note, args.id)); log(c, args.id, "status", f"{args.status} {args.note or ''}", "agent"); c.commit()


# ---------- steps 5–9 ----------
def _pl():
    sys.path.insert(0, str(ROOT / "src")); import pipeline; return pipeline

def cmd_export_package(a):
    c = db(); d = _pl().export_package(c, a.id); c.execute("update jobs set status='packaging' where id=?", (a.id,)); log(c, a.id, "export_package"); c.commit(); print(d / "job.json")

def cmd_render_cv(a): print(_pl().render_cv(a.id))

def cmd_claim_check(a):
    c = db(); ok, probs = _pl().claim_check(a.id)
    c.execute("update jobs set status=? where id=?", ("awaiting_approval" if ok else "blocked", a.id)); log(c, a.id, "claim_check", "PASS" if ok else "; ".join(probs)[:500]); c.commit()
    print("PASS" if ok else "BLOCKED\n  " + "\n  ".join(probs))

def cmd_approve(a):
    c = db(); c.execute("update jobs set status='approved' where id=?", (a.id,)); log(c, a.id, "approved_edited" if a.edited else "approved_clean", actor="me"); c.commit(); print("approved")

def cmd_report(a):
    r = _pl().report(db()); print(json.dumps(r, indent=1) if a.json else "\n".join(f"{k}: {v}" for k, v in r.items()))

def cmd_send_email(a):
    c = db(); pl = _pl(); cap = pl.CFG["caps"]["emails"]
    today = datetime.now(timezone.utc).date().isoformat()
    n = c.execute("select count(*) from events where action='emailed' and at like ?", (today + "%",)).fetchone()[0]
    if n >= cap: sys.exit(f"daily email cap reached ({cap})")
    j = c.execute("select status from jobs where id=?", (a.id,)).fetchone()
    if j["status"] != "approved": sys.exit("not approved")
    d = pl.PKG / a.id; txt = (d / "email.md").read_text()
    subj = re.search(r"^Subject:\s*(.+)$", txt, re.M).group(1); body = re.sub(r"^Subject:.*\n+", "", txt, flags=re.M)
    mid = pl.send_email(a.to, subj, body, [d / pl.CV_NAME])
    c.execute("update jobs set status='submitted' where id=?", (a.id,)); log(c, a.id, "emailed", f"{a.to} {mid}"); c.commit(); print("sent", a.to)

# ---------- outreach ----------
def _or():
    sys.path.insert(0, str(ROOT / "src")); import outreach; return outreach
def cmd_export_scout(a): print(_or().export_scout(a.limit) or "no new leads")
def cmd_ingest_scout(a): print("scouted", _or().ingest_scout())
def cmd_export_outreach(a): print(_or().export_outreach(a.id) / "lead.json")
def cmd_outreach_check(a):
    ok, probs = _or().check(a.id); c = db()
    c.execute("update leads set status=? where id=?", ("awaiting_approval" if ok else "blocked", a.id)); c.commit()
    print("PASS" if ok else "BLOCKED\n  " + "\n  ".join(probs))
def cmd_send_outreach(a): print("sent to", _or().send(a.id, a.followup))
def cmd_leads(a):
    for r in db().execute("select id,company,fit_score,contact_name,contact_role,email,email_conf,status from leads order by coalesce(fit_score,0) desc limit ?", (a.n,)):
        print(f"{r['id']} {str(r['fit_score'] or ''):>3} {r['status']:17} {r['company'][:26]:26} {(r['contact_name'] or '')[:20]:20} {r['email'] or ''} [{r['email_conf'] or ''}]")

def cmd_hunter(a):
    sys.path.insert(0, str(ROOT / "src")); import finder
    if not finder.hunter_key(): sys.exit("No Hunter key. Set HUNTER_API_KEY in .env (optional, see SETUP.md).")
    c = db(); n = ok = 0
    rows = c.execute("select id,company,domain,contact_name from leads where status='no_email' and contact_name!='' and domain!='' limit ?", (a.limit,)).fetchall()
    for r in rows:
        parts = r["contact_name"].split()
        if len(parts) < 2: continue
        res = finder.hunter_find(r["domain"], parts[0], parts[-1]); n += 1
        if not res: break
        good = res["confidence"] in ("verified", "pattern")
        c.execute("update leads set email=coalesce(?,email), email_conf=?, status=?, note=coalesce(note,'')||? where id=?",
                  (res["email"], res["confidence"], "researched" if good else "no_email", " | " + "; ".join(res["evidence"]), r["id"]))
        c.commit(); ok += good
        print(f"{r['company'][:20]:20} {r['contact_name'][:22]:22} {res['email']} [{res['confidence']}] {res['evidence'][0]}")
        if "quota" in res["evidence"][0]: break
    print(f"checked {n}, now sendable {ok}")

if __name__ == "__main__":
    p = argparse.ArgumentParser(); s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("fetch"); s.add_parser("status"); s.add_parser("ingest-matches"); s.add_parser("reclassify")
    e = s.add_parser("export-match"); e.add_argument("--limit", type=int, default=40)
    t = s.add_parser("top"); t.add_argument("--n", type=int, default=20)
    ss = s.add_parser("set-status"); ss.add_argument("id"); ss.add_argument("status"); ss.add_argument("--note")
    for name in ("export-package", "render-cv", "claim-check"):
        x = s.add_parser(name); x.add_argument("id")
    x = s.add_parser("approve"); x.add_argument("id"); x.add_argument("--edited", action="store_true")
    x = s.add_parser("export-scout"); x.add_argument("--limit", type=int, default=5)
    s.add_parser("ingest-scout")
    for name in ("export-outreach", "outreach-check"):
        x = s.add_parser(name); x.add_argument("id")
    x = s.add_parser("send-outreach"); x.add_argument("id"); x.add_argument("--followup", action="store_true")
    x = s.add_parser("leads"); x.add_argument("--n", type=int, default=30)
    x = s.add_parser("hunter"); x.add_argument("--limit", type=int, default=60)
    x = s.add_parser("set-pay"); x.add_argument("--min", type=int, required=True); x.add_argument("--note")
    x = s.add_parser("report"); x.add_argument("--json", action="store_true")
    x = s.add_parser("send-email"); x.add_argument("id"); x.add_argument("--to", required=True)
    x = s.add_parser("apply"); x.add_argument("id"); x.add_argument("--submit", action="store_true"); x.add_argument("--headless", action="store_true"); x.add_argument("--handoff", action="store_true")
    a = p.parse_args()
    if (DATA / "PAUSE").exists() and a.cmd not in ("status", "top"): sys.exit("PAUSED (data/PAUSE exists)")
    {"fetch": fetch, "status": status, "export-match": export_match, "ingest-matches": ingest_matches, "top": top, "set-status": set_status, "reclassify": reclassify, "export-package": cmd_export_package, "render-cv": cmd_render_cv,
     "claim-check": cmd_claim_check, "approve": cmd_approve, "report": cmd_report, "set-pay": set_pay, "export-scout": cmd_export_scout, "ingest-scout": cmd_ingest_scout, "export-outreach": cmd_export_outreach, "outreach-check": cmd_outreach_check, "send-outreach": cmd_send_outreach, "leads": cmd_leads, "hunter": cmd_hunter, "send-email": cmd_send_email,
     "apply": lambda a: (sys.path.insert(0, str(ROOT / "src")), __import__("apply").run(a.id, a.submit, a.handoff))}[a.cmd](a)
