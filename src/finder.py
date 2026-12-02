"""Our own email finder (no paid APIs, no SMTP probing; port 25 is blocked on most home networks).

find(domain, first, last) → {"email", "confidence": verified|pattern|guess|none, "evidence": [...]}
  verified = the exact address is published (company site / GitHub commits) or has a Gravatar
  pattern  = the company's pattern is proven by ≥1 other real address on the domain
  guess    = pattern not proven: NEVER emailed by the engine
"""
import hashlib, re, unicodedata
from collections import Counter
import httpx

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) job-desk/0.1"}
EMAIL = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-z]{2,}")
PAGES = ["", "about", "team", "company", "contact", "careers", "press"]
GENERIC = {"careers", "jobs", "hiring", "recruiting", "talent", "hello", "hi", "info", "contact", "team", "people", "design", "hr", "work", "join"}
SKIP = {"noreply", "no-reply", "privacy", "legal", "support", "abuse", "security", "dpo", "gdpr", "billing", "sales", "press", "media", "example"}

def norm(s): return re.sub(r"[^a-z]", "", unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower())

PATTERNS = {  # name → builder(first, last)
    "first": lambda f, l: f, "first.last": lambda f, l: f"{f}.{l}", "firstlast": lambda f, l: f + l, "flast": lambda f, l: f[0] + l,
    "first_last": lambda f, l: f"{f}_{l}", "f.last": lambda f, l: f"{f[0]}.{l}", "firstl": lambda f, l: f + l[0], "last": lambda f, l: l,
    "last.first": lambda f, l: f"{l}.{f}", "first-last": lambda f, l: f"{f}-{l}",
}

def site_emails(domain, client):
    found = {}
    for p in PAGES:
        try:
            r = client.get(f"https://{domain}/{p}", timeout=6)
            if r.status_code != 200: continue
            for e in set(EMAIL.findall(r.text)):
                e = e.lower().rstrip(".")
                if e.endswith("@" + domain) and not e.endswith((".png", ".jpg")): found.setdefault(e, f"https://{domain}/{p}")
        except Exception: pass
    return found

def github_emails(domain, client, org_hint=None):
    """Public commit author emails on the company's domain, from the org's most recently pushed repos."""
    out = {}; base = org_hint or domain.split(".")[0]
    for org in dict.fromkeys([base, base + "hq", base + "-hq", base + "app"]):
        try:
            r = client.get(f"https://api.github.com/orgs/{org}/repos", params={"sort": "pushed", "per_page": 4}, timeout=12)
            if r.status_code != 200: continue
            for repo in r.json()[:4]:
                cs = client.get(f"https://api.github.com/repos/{org}/{repo['name']}/commits", params={"per_page": 100}, timeout=15)
                if cs.status_code != 200: continue
                for it in cs.json():
                    a_ = (it.get("commit") or {}).get("author") or {}
                    e = (a_.get("email") or "").lower()
                    if e.endswith("@" + domain): out.setdefault(e, a_.get("name", ""))
            if out: break
        except Exception: pass
    return out

def gravatar(email, client):
    try:
        h = hashlib.md5(email.strip().lower().encode()).hexdigest()
        return client.get(f"https://gravatar.com/avatar/{h}?d=404", timeout=8).status_code == 200
    except Exception: return False

def infer_pattern(named):
    """named: {email: 'Full Name'} → most common pattern name, with count."""
    votes = Counter()
    for e, name in named.items():
        local = e.split("@")[0]; parts = [norm(x) for x in (name or "").split() if norm(x)]
        if len(parts) < 2: continue
        f, l = parts[0], parts[-1]
        for k, fn in PATTERNS.items():
            if fn(f, l) == local: votes[k] += 1
    return votes.most_common(1)[0] if votes else (None, 0)

def find(domain, first, last, client=None):
    own = client is None
    client = client or httpx.Client(headers=UA, follow_redirects=True)
    f, l = norm(first), norm(last); ev = []
    try:
        pub = site_emails(domain, client); gh = github_emails(domain, client)
        allpub = {**{e: "" for e in pub}, **gh}
        for e in allpub:
            if f and e.split("@")[0] in {fn(f, l) for fn in PATTERNS.values()} and l:
                return dict(email=e, confidence="verified", evidence=[f"published: {pub.get(e) or 'GitHub commits'}"])
        pat, n = infer_pattern(gh)
        cands = [PATTERNS[pat](f, l) + "@" + domain] if pat else [PATTERNS[k](f, l) + "@" + domain for k in ("first", "first.last", "flast", "firstlast")]
        for cand in cands:
            if gravatar(cand, client): return dict(email=cand, confidence="verified", evidence=["Gravatar profile exists"])
        if pat: return dict(email=cands[0], confidence="pattern" if n >= 1 else "guess", evidence=[f"pattern {pat} seen on {n} real address(es) at {domain}"])
        generic = sorted(e for e in pub if e.split("@")[0] in GENERIC)
        if generic: return dict(email=generic[0], confidence="verified", evidence=[f"company inbox published at {pub[generic[0]]}"], generic=True)
        return dict(email=cands[0] if cands else None, confidence="guess", evidence=["no public pattern found"])
    finally:
        if own: client.close()

def company_inbox(domain, client=None):
    """Best published team inbox (careers@/hello@…) for a no-name outreach fallback."""
    own = client is None; client = client or httpx.Client(headers=UA, follow_redirects=True)
    try:
        pub = site_emails(domain, client)
        for pref in ("careers", "jobs", "hiring", "talent", "design", "hello", "hi", "team", "contact", "info"):
            for e in pub:
                if e.split("@")[0] == pref: return dict(email=e, confidence="verified", evidence=[f"published at {pub[e]}"], generic=True)
        return None
    finally:
        if own: client.close()

if __name__ == "__main__":
    import json, sys
    print(json.dumps(find(*sys.argv[1:4]) if len(sys.argv) == 4 else company_inbox(sys.argv[1]), indent=1))

# ---------- Hunter.io (optional paid layer; key in HUNTER_API_KEY or macOS Keychain "job-desk-hunter") ----------
def hunter_key():
    import pipeline
    return pipeline.secret("HUNTER_API_KEY", "job-desk-hunter")

def hunter_find(domain, first, last, client=None):
    """Hunter email-finder + its built-in verification. Only 'valid' (or score ≥ 90) counts as verified;
    accept-all servers with a high score count as 'pattern'; anything else stays a guess (never sent)."""
    key = hunter_key()
    if not key: return None
    own = client is None; client = client or httpx.Client(timeout=20)
    try:
        r = client.get("https://api.hunter.io/v2/email-finder", params=dict(domain=domain, first_name=first, last_name=last, api_key=key))
        if r.status_code == 429: return dict(email=None, confidence="none", evidence=["hunter: rate/quota limit"])
        d = (r.json() or {}).get("data") or {}
        email, score = d.get("email"), d.get("score") or 0
        status = ((d.get("verification") or {}).get("status") or "").lower()
        if not email: return dict(email=None, confidence="none", evidence=["hunter: not found"])
        conf = "verified" if status == "valid" or score >= 90 else ("pattern" if status == "accept_all" and score >= 80 else "guess")
        return dict(email=email, confidence=conf, evidence=[f"hunter: score {score}, verification {status or 'n/a'}"])
    except Exception as e:
        return dict(email=None, confidence="none", evidence=[f"hunter error: {str(e)[:60]}"])
    finally:
        if own: client.close()

# =================== Our own Hunter: pattern database v2 ===================
import sqlite3, urllib.parse, json as _json
from pathlib import Path as _P
_DB = _P(__file__).resolve().parent.parent / "data" / "jobs.db"
def _db():
    c = sqlite3.connect(_DB)
    c.executescript("""create table if not exists known_emails(email text primary key, domain text, name text, source text, seen text);
                       create table if not exists email_patterns(domain text primary key, votes text, total int, updated text);""")
    return c

def keyserver_emails(domain, client):
    """Public PGP keyservers support substring search by domain and return 'Full Name <email>' user IDs."""
    out = {}
    try:
        r = client.get("https://keyserver.ubuntu.com/pks/lookup", params=dict(search="@" + domain, op="index", options="mr"), timeout=15)
        for line in r.text.splitlines():
            if not line.startswith("uid:"): continue
            uid = urllib.parse.unquote(line.split(":")[1])
            m = re.match(r"\s*(.*?)\s*<([^>]+)>", uid)
            if m and m.group(2).lower().endswith("@" + domain): out.setdefault(m.group(2).lower(), m.group(1))
    except Exception: pass
    return out

def github_member_emails(domain, client, org=None, limit=12):
    out = {}; org = org or domain.split(".")[0]
    try:
        r = client.get(f"https://api.github.com/orgs/{org}/public_members", params={"per_page": limit}, timeout=12)
        if r.status_code != 200: return out
        for m in r.json()[:limit]:
            u = client.get(f"https://api.github.com/users/{m['login']}", timeout=10).json()
            e = (u.get("email") or "").lower()
            if e.endswith("@" + domain): out[e] = u.get("name") or ""
    except Exception: pass
    return out

def sitemap_emails(domain, client, max_pages=25):
    found = {}
    try:
        sm = client.get(f"https://{domain}/sitemap.xml", timeout=8).text
        urls = re.findall(r"<loc>([^<]+)</loc>", sm)
        urls = sorted(urls, key=lambda u: not re.search(r"about|team|press|news|blog|legal|contact|people|leadership|imprint|security", u))[:max_pages]
        for u in urls:
            try:
                for e in set(EMAIL.findall(client.get(u, timeout=6).text)):
                    e = e.lower()
                    if e.endswith("@" + domain): found.setdefault(e, u)
            except Exception: pass
    except Exception: pass
    return found

def learn(domain, client):
    """Collect real addresses from every free source, store them, and vote on the domain's pattern."""
    c = _db(); now_ = __import__("datetime").datetime.now().isoformat(timespec="seconds")
    named = {}
    named.update(keyserver_emails(domain, client)); named.update(github_emails(domain, client)); named.update(github_member_emails(domain, client))
    plain = {**site_emails(domain, client), **sitemap_emails(domain, client)}
    for e, n in named.items(): c.execute("insert or ignore into known_emails values(?,?,?,?,?)", (e, domain, n, "named-source", now_))
    for e, src in plain.items(): c.execute("insert or ignore into known_emails values(?,?,?,?,?)", (e, domain, "", src, now_))
    votes = Counter()
    for e, name in named.items():
        local = e.split("@")[0]; parts = [norm(x) for x in (name or "").split() if norm(x)]
        if len(parts) < 2 or local.split("+")[0] in GENERIC | SKIP: continue
        for k, fn in PATTERNS.items():
            if fn(parts[0], parts[-1]) == local: votes[k] += 1; break
    c.execute("insert or replace into email_patterns values(?,?,?,?)", (domain, _json.dumps(votes), sum(votes.values()), now_))
    c.commit(); c.close()
    return votes, named, plain

def find2(domain, first, last, client=None):
    """verified = exact address seen in public sources or has a Gravatar; pattern = domain pattern proven by ≥2 named
    addresses with ≥60% share; guess = anything else (never sent)."""
    own = client is None; client = client or httpx.Client(headers=UA, follow_redirects=True)
    try:
        f, l = norm(first), norm(last)
        c = _db(); row = c.execute("select votes,total from email_patterns where domain=?", (domain,)).fetchone()
        known = {r[0] for r in c.execute("select email from known_emails where domain=?", (domain,))}; c.close()
        if not row: votes, named, plain = learn(domain, client); known |= set(named) | set(plain)
        else: votes = Counter(_json.loads(row[0]))
        cands = [PATTERNS[k](f, l) + "@" + domain for k, _ in votes.most_common()] + [PATTERNS[k](f, l) + "@" + domain for k in PATTERNS if k not in votes]
        for cand in cands:
            if cand in known: return dict(email=cand, confidence="verified", evidence=["seen in public sources"])
        for cand in cands[:4]:
            if gravatar(cand, client): return dict(email=cand, confidence="verified", evidence=["Gravatar profile exists"])
        total = sum(votes.values())
        if total >= 2:
            k, n = votes.most_common(1)[0]
            if n / total >= 0.6: return dict(email=PATTERNS[k](f, l) + "@" + domain, confidence="pattern", evidence=[f"pattern {k}: {n}/{total} named addresses at {domain}"])
            return dict(email=PATTERNS[k](f, l) + "@" + domain, confidence="guess", evidence=[f"mixed patterns at {domain}: {dict(votes)}"])
        return dict(email=cands[0], confidence="guess", evidence=[f"not enough public evidence ({total} named addresses)"])
    finally:
        if own: client.close()
