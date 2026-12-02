"""Approve every packaged job whose claim check PASSes, then submit off-screen. CAPTCHA puzzles → Finish batch."""
import json, sqlite3, subprocess, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent; PY = sys.executable; DESK = str(ROOT / "src/desk.py")
c = sqlite3.connect(ROOT / "data/jobs.db")
ids = [r[0] for r in c.execute("select id from jobs where status in ('packaging','awaiting_approval','approved')")]
for i in ids:
    if not (ROOT / "packages" / i / "resume.json").exists(): continue
    out = subprocess.run([PY, DESK, "claim-check", i], capture_output=True, text=True, cwd=ROOT).stdout
    if not out.startswith("PASS"): print(i, "BLOCKED"); continue
    subprocess.run([PY, DESK, "approve", i], capture_output=True, cwd=ROOT)
    subprocess.run([PY, DESK, "apply", i, "--submit"], capture_output=True, text=True, cwd=ROOT, timeout=300)
    st = sqlite3.connect(ROOT / "data/jobs.db").execute("select company, title, status from jobs where id=?", (i,)).fetchone()
    print(i, *st, flush=True)
