"""Job Desk queue: Gate 1 (pursue/skip) and Gate 2 (approve/edit). http://localhost:10131"""
import json, re, sqlite3, subprocess, sys
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import yaml
ME = (yaml.safe_load((ROOT / "config" / "config.yaml").read_text()) or {}).get("me", {})
CV_NAME = re.sub(r"[^A-Za-z0-9]+", "-", ME.get("full_name", "My Name")).strip("-") + "-CV.pdf"
PY = sys.executable; DESK = str(ROOT / "src" / "desk.py")

def q(sql, args=()):
    c = sqlite3.connect(ROOT / "data" / "jobs.db"); c.row_factory = sqlite3.Row
    r = [dict(x) for x in c.execute(sql, args)]; c.commit(); c.close(); return r

def desk(*a): return subprocess.run([PY, DESK, *a], capture_output=True, text=True, cwd=ROOT).stdout

class H(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k): super().__init__(*a, directory=str(ROOT), **k)
    def log_message(self, *a): pass
    def j(self, obj, code=200):
        b = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", len(b)); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if "/." in self.path or self.path.startswith(("/config", "/profile", "/data", "/src")): return self.j({"error": "not served"}, 404)
        if self.path in ("/", "/queue"): self.path = "/ui/queue.html"; return super().do_GET()
        if self.path == "/api/board":
            jobs = q("""select j.id,j.company,j.title,j.location,j.status,j.apply_method,j.apply_url,j.salary,j.pay_min,j.pay_max,j.eligibility,j.eligibility_reason,j.note,m.score,m.hook,m.data
                       from jobs j join matches m on m.job_id=j.id where m.score>=75 or j.status in ('needs_you','submitted','approved','awaiting_approval','blocked') order by m.score desc""")
            for x in jobs:
                d = json.loads(x.pop("data") or "{}"); x["gaps"] = d.get("gaps", []); x["concerns"] = d.get("concerns", []); x["confidence"] = d.get("confidence")
                p = ROOT / "packages" / x["id"]
                x["pkg"] = {f: (p / f).read_text() for f in ("note.md", "email.md") if (p / f).exists()}
                x["cv_name"] = CV_NAME; x["has_cv"] = (p / CV_NAME).exists(); x["shot"] = (p / "apply.png").exists()
                ev = q("select detail from events where job_id=? and action='claim_check' order by id desc limit 1", (x["id"],))
                x["claim"] = ev[0]["detail"] if ev else None
            rep = json.loads(desk("report", "--json") or "{}")
            return self.j(dict(jobs=jobs, report=rep))
        if self.path == "/api/finish":
            return self.j(dict(jobs=q("select j.id,j.company,j.title,j.status,j.note from jobs j where j.status='captcha_wall'")))
        if self.path == "/api/all":
            rows = q("""select j.id,j.company,j.title,j.location,j.status,j.apply_method,j.apply_url,j.pay_min,j.pay_max,j.eligibility,j.eligibility_reason,m.score,m.hook
                       from jobs j join matches m on m.job_id=j.id where j.status not in ('board_only') order by m.score desc""")
            return self.j(dict(jobs=rows))
        if self.path == "/api/leads":
            leads = q("select * from leads where status not in ('new','dead') order by coalesce(fit_score,0) desc")
            for l in leads:
                p = ROOT / "packages" / f"lead-{l['id']}"
                l["draft"] = (p / "email.md").read_text() if (p / "email.md").exists() else None
                l["sources"] = json.loads(l.pop("email_evidence") or "{}")
            return self.j(dict(leads=leads))
        return super().do_GET()
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); body = json.loads(self.rfile.read(n) or b"{}")
        fm = re.match(r"/api/finish/(\w+)$", self.path)
        if fm:
            subprocess.Popen([PY, DESK, "apply", fm.group(1), "--handoff", "--visible"], cwd=ROOT, stdout=open(ROOT / "data" / "finish.log", "a"), stderr=subprocess.STDOUT)
            return self.j({"ok": True})
        lm = re.match(r"/api/lead/(approve|send|skip)/(\w+)$", self.path)
        if lm:
            act, lid = lm.groups(); p = ROOT / "packages" / f"lead-{lid}"
            if act == "skip": q("update leads set status='dead', note='skipped by me' where id=?", (lid,))
            elif act == "approve":
                if body.get("draft") and (p / "email.md").exists() and body["draft"].strip() != (p / "email.md").read_text().strip():
                    (p / "email.md").write_text(body["draft"].strip() + "\n")
                out = desk("outreach-check", lid)
                if not out.startswith("PASS"): return self.j({"ok": False, "claim": out})
                q("update leads set status='approved' where id=?", (lid,))
            elif act == "send":
                r = subprocess.run([PY, DESK, "send-outreach", lid], capture_output=True, text=True, cwd=ROOT)
                if r.returncode: return self.j({"ok": False, "claim": (r.stderr or r.stdout)[-300:]})
            q("insert into events(job_id,at,actor,action,detail) values(?,?,?,?,?)", ("lead-" + lid, datetime.now(timezone.utc).isoformat(timespec="seconds"), "me", "lead_" + act, ""))
            return self.j({"ok": True})
        m = re.match(r"/api/(pursue|skip|approve)/(\w+)$", self.path)
        if not m: return self.j({"error": "bad path"}, 404)
        act, jid = m.groups()
        if act == "skip":
            q("update jobs set status='skipped', note='skipped by me' where id=?", (jid,))
        elif act == "pursue":
            q("update jobs set status='pursue' where id=?", (jid,))
        elif act == "approve":
            p = ROOT / "packages" / jid; edited = False
            if "note" in body and (p / "note.md").exists() and body["note"].strip() != (p / "note.md").read_text().strip():
                (p / "note.md").write_text(body["note"].strip() + "\n"); edited = True
                out = desk("claim-check", jid)
                if not out.startswith("PASS"): return self.j({"ok": False, "claim": out})
            desk("approve", jid, *(["--edited"] if edited else []))
        q("insert into events(job_id,at,actor,action,detail) values(?,?,?,?,?)", (jid, datetime.now(timezone.utc).isoformat(timespec="seconds"), "me", "gate_" + act, ""))
        return self.j({"ok": True})

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 10131
    print(f"Job Desk queue on http://localhost:{port}"); ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
