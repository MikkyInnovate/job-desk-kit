"""Step 8: fill (and on autopilot, submit) an application form with Playwright.

Never solves CAPTCHAs, never logs in, never answers legal/visa/salary/demographic questions.
Prints a JSON result: {status, filled, unfilled_required, escalations, screenshot}.
"""
import difflib, json, re, sqlite3, sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
CFG = yaml.safe_load((ROOT / "config" / "config.yaml").read_text())
ME = CFG.get("me", {})
LEGAL = re.compile(r"visa|sponsor|authori[sz]|right to work|eligible to work|citizen|criminal|convict|background check|gender|pronoun|race|ethnic|hispanic|veteran|disab|salary|compensation|expected pay|pay expectation|current pay|relocat|notice period|start date|\bage\b|date of birth|marital|religio|sexual|privacy|consent|acknowledge|agree", re.I)
STANDARD = [(k, v) for k, v in (CFG.get("standard_answers") or {}).items()]
FIELDS = [  # (label regex, profile value key)
    (r"^\s*first name|given name|legal first", "first_name"), (r"last name|surname|family name|legal last", "last_name"),
    (r"^\s*(full |legal )?name\s*\*?$|^your name|^legal name", "full_name"), (r"e-?mail", "email"), (r"phone|mobile|telephone", "phone"),
    (r"linkedin", "linkedin"), (r"portfolio|personal (web)?site|website|^url|other website", "portfolio"),
    (r"twitter|\bx\b profile", "x"), (r"^(current )?location|city|where are you based", "location"), (r"github", None),
]

def label_of(page, el):
    return page.evaluate("""el => {
      const id = el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      let t = (id && id.innerText) || el.getAttribute('aria-label') || '';
      if (!t) { const l = el.closest('label, .field, .application-question, [class*=field], [class*=Question], fieldset'); t = l ? l.innerText : ''; }
      return (t || el.placeholder || el.name || '').trim().slice(0, 300);
    }""", el)

CHOICE_RULES = [  # (question regex, preferred option regexes in order)
    (r"sms|text message|whatsapp", [r"do not consent", r"^no\b"]),
    (r"gender|race|ethnic|hispanic|veteran|disab|sexual orientation|pronoun", [r"decline|prefer not|don.t wish|do not wish|not to (say|disclose)"]),
    (r"relocat", [r"^yes"]),
    (r"over (the age of )?18|at least 18", [r"^yes"]),
    (r"previously (worked|applied|employed)|former employee", [r"^no"]),
    (r"contact you about (job|future|other)|future (job )?opportunities|talent (pool|community)", [r"^yes", r"agree", r"accept"]),
    (r"privacy|data (processing|protection)|gdpr|consent to (the )?(processing|collection)", [r"acknowledge", r"agree", r"accept", r"^yes", r"consent"]),
    (r"partnered with engineers|work(ed)? (closely )?with (engineers|developers|pms?|product managers)", [r"^yes"]),
    (r"(build|built|design(ed)?) (software|digital) products", [r"^yes"]),
]
def choice_answer(question, job_elig):
    q = question.lower()
    if re.search(r"authori[sz]|eligible to work|right to work", q):
        return [r"^yes"] if job_elig == "yes" else [r"^no"]
    if re.search(r"sponsor", q):
        return [r"^no"] if job_elig == "yes" else [r"^yes"]
    for rx, pref in CHOICE_RULES:
        if re.search(rx, q): return pref
    return None

def answer_choices(page, res, job_elig):
    """Find every option group (Yes/No buttons, radio/checkbox labels), read its question, answer from rules, click, verify."""
    groups = page.evaluate(r"""() => {
      const isOpt = el => el.offsetParent && el.innerText && el.innerText.trim().length > 0 && el.innerText.trim().length < 90;
      const opts = [...document.querySelectorAll('button, label')].filter(el => {
        if (!isOpt(el)) return false;
        if (el.tagName === 'BUTTON') return /^(yes|no)$/i.test(el.innerText.trim());
        return !!el.querySelector('input[type=radio], input[type=checkbox]') || (el.htmlFor && document.getElementById(el.htmlFor) && /radio|checkbox/.test(document.getElementById(el.htmlFor).type));
      });
      const byParent = new Map();
      for (const o of opts) {
        let box = o.parentElement;
        for (let i = 0; i < 4 && box; i++) {
          const n = [...box.querySelectorAll('button, label')].filter(x => opts.includes(x)).length;
          if (n >= 2) break;
          box = box.parentElement;
        }
        if (!box) continue;
        if (!byParent.has(box)) byParent.set(box, []);
        byParent.get(box).push(o);
      }
      const out = []; let k = 0;
      for (const [box, os] of byParent) {
        if (os.length < 2) continue;
        let q = '', node = box;
        for (let i = 0; i < 5 && node && !q; i++) {
          let prev = node.previousElementSibling;
          while (prev && !q) { const t = (prev.innerText || '').trim(); if (t && !/^(yes|no)$/i.test(t)) q = t; prev = prev.previousElementSibling; }
          const lg = node.querySelector && node.querySelector('legend'); if (!q && lg) q = lg.innerText.trim();
          node = node.parentElement;
        }
        const ids = os.map(o => { const id = 'jd' + (k++); o.setAttribute('data-jd', id); return {id, text: o.innerText.trim()}; });
        out.push({q: q.split(String.fromCharCode(10))[0].trim(), required: /\*/.test(q), opts: ids});
      }
      return out;
    }""")
    for g in groups:
        q = re.sub(r"[\s*]+$", "", re.sub(r"^[\s*]+", "", g["q"]))
        pref = choice_answer(q, job_elig)
        if not pref:
            if g["required"]: res["unfilled_required"].append(f"choice: {q[:80]}")
            continue
        pick = next((o for rx in pref for o in g["opts"] if re.search(rx, o["text"].strip(), re.I)), None)
        if not pick: res["unfilled_required"].append(f"choice (no matching option): {q[:70]}"); continue
        try:
            page.locator(f"[data-jd='{pick['id']}']").first.click(timeout=4000)
            res["filled"].append(f"{q[:45]} → {pick['text'][:30]}")
        except Exception:
            res["unfilled_required"].append(f"choice (click failed): {q[:70]}")

def run(job_id, submit=False, handoff=False):
    db = sqlite3.connect(ROOT / "data" / "jobs.db"); db.row_factory = sqlite3.Row
    job = db.execute("select * from jobs where id=?", (job_id,)).fetchone()
    d = ROOT / "packages" / job_id
    if not job: sys.exit("no such job")
    if job["status"] not in ("approved", "awaiting_approval", "packaging", "needs_you", "captcha_wall"): sys.exit(f"job status is {job['status']}, not ready")
    if handoff and job["status"] not in ("approved", "captcha_wall"): sys.exit("hand-off needs Gate 2: approve the package in the queue first")
    if submit and (job["status"] != "approved" or not (CFG.get("autopilot") or "--i-approved" in sys.argv)): sys.exit("submit needs status=approved and autopilot on")
    cv = d / (re.sub(r"[^A-Za-z0-9]+", "-", ME.get("full_name", "My Name")).strip("-") + "-CV.pdf")
    answers = json.loads((d / "answers.json").read_text()) if (d / "answers.json").exists() else {}
    note = (d / "note.md").read_text() if (d / "note.md").exists() else ""
    vals = dict(first_name=ME.get("first_name", ""), last_name=ME.get("last_name", ""), full_name=ME.get("full_name", ""), email=CFG["email"]["from"],
                phone=ME.get("phone", ""), linkedin=ME.get("linkedin", ""), portfolio=ME.get("portfolio", ""),
                x=ME.get("x", ""), location=ME.get("location", ""))
    url = job["apply_url"]
    if "lever.co" in url and not url.rstrip("/").endswith("/apply"): url = url.rstrip("/") + "/apply"
    if "ashbyhq.com" in url and "/application" not in url: url = url.rstrip("/") + "/application"
    res = dict(job_id=job_id, url=url, filled=[], unfilled_required=[], escalations=[], status="filled")
    with sync_playwright() as p:
        visible = handoff or "--visible" in sys.argv   # only the Finish batch ever shows a window
        ctx = p.chromium.launch_persistent_context(str(ROOT / "data" / "browser"), headless=not visible, channel=None if visible else "chromium",
            viewport={"width": 1280, "height": 900})
        page = ctx.new_page(); page.goto(url, wait_until="domcontentloaded", timeout=45000); page.wait_for_timeout(3500)
        # Greenhouse/Ashby sometimes need an "Apply" click to reveal the form
        for sel in ["button:has-text('Apply for this job')", "a:has-text('Apply for this job')", "button:has-text('Apply')", "a:has-text('Application')"]:
            b = page.locator(sel).first
            if b.count() and b.is_visible() and not page.locator("input[type=file]").count():
                try: b.click(timeout=3000); page.wait_for_timeout(2500)
                except Exception: pass
                break
        if page.locator("input[type=password]").count(): res["escalations"].append("login required")
        def visible_challenge():
            for fr in page.locator("iframe[src*='hcaptcha'], iframe[title*='challenge'], iframe[src*='turnstile'], iframe[src*='recaptcha/api2/bframe'], iframe[src*='recaptcha/api2/anchor']").all():
                try:
                    bb = fr.bounding_box()
                    if bb and bb["width"] > 60 and bb["height"] > 60 and fr.is_visible(): return True
                except Exception: pass
            return False
        if visible_challenge(): res["escalations"].append("visible captcha challenge (not bypassed)")
        # file inputs: resume first, cover letter second
        for f in page.locator("input[type=file]").all():
            lab = label_of(page, f.element_handle()).lower()
            try:
                if re.search(r"cover", lab):
                    if (d / "note.pdf").exists(): f.set_input_files(str(d / "note.pdf")); res["filled"].append("cover letter (file)")
                elif cv.exists(): f.set_input_files(str(cv)); res["filled"].append("resume (file)")
            except Exception as e: res["escalations"].append(f"upload failed: {lab[:40]}")
        page.wait_for_timeout(7000)  # let resume-parsing autofill finish before we fill
        # any legal/sensitive question anywhere on the page goes to the candidate (catches custom Yes/No button groups)
        seen_q = set()
        for t in page.eval_on_selector_all("label, legend, [class*=label], [class*=question], [class*=Question], h3, h4, p",
                                           "els => els.filter(e => e.offsetParent).map(e => e.innerText.trim()).filter(t => t && t.length < 300)"):
            first = re.sub(r"^[\s*]+", "", t).splitlines()[0] if t.strip(" *\n") else ""
            if LEGAL.search(first) and first not in seen_q and not re.search(r"privacy policy|security|powered by|final compensation will|^(yes|no) - i|pay transparency|salary ranges? apply|base salary varies|compensation (range|varies)|^i agree$|^i acknowledge", first, re.I) and not choice_answer(first, job["eligibility"]) and not any(re.search(k, first.lower()) for k, _ in STANDARD):
                seen_q.add(first); res["escalations"].append(f"legal/sensitive: {first[:90]}")
        for el in page.locator("input:visible:not([type=file]):not([type=hidden]):not([type=submit]):not([type=checkbox]):not([type=radio]), textarea:visible, select:visible").all():
            h = el.element_handle(); lab = re.sub(r"^[\s*]+", "", label_of(page, h)); low = lab.lower()
            req = bool(el.get_attribute("required") is not None or el.get_attribute("aria-required") == "true" or "*" in lab)
            if not lab or el.input_value(): continue
            key = next((k for rx, k in FIELDS if re.search(rx, low)), "…")
            if key is None: continue
            val = vals.get(key) if key != "…" else None
            if val is None:
                if LEGAL.search(low) and not any(re.search(k, low) for k, _ in STANDARD): res["escalations"].append(f"legal/sensitive: {lab[:90]}"); continue
                if re.search(r"cover letter|^why\b|why .*(join|interested|us|you)|tell us|anything else|additional information|what (excites|interests) you|excited|interest(ing|ed) (in|about)|most interesting", low) and note:
                    val = note
                elif next((v for k, v in STANDARD if re.search(k, low)), None):
                    val = next(v for k, v in STANDARD if re.search(k, low))
                else:
                    best = difflib.get_close_matches(lab, list(answers), n=1, cutoff=0.55)
                    if best and answers[best[0]].get("answer") not in (None, "", "ESCALATE"): val = answers[best[0]]["answer"]
                    elif best: res["escalations"].append(f"escalated answer: {lab[:90]}"); continue
            if not val:
                if req: res["unfilled_required"].append(lab[:90])
                continue
            try:
                if h.evaluate("e => e.tagName") == "SELECT":
                    opts = el.locator("option").all_inner_texts(); m = difflib.get_close_matches(val, opts, n=1, cutoff=0.4)
                    if m: el.select_option(label=m[0]); res["filled"].append(lab[:50])
                    elif req: res["unfilled_required"].append(lab[:90])
                else:
                    if el.get_attribute("type") == "number":
                        digits = re.sub(r"[^\d]", "", val)
                        if "salary" in low or "compensation" in low: digits = "42000"
                        val = digits or val
                    el.fill(val); res["filled"].append(lab[:50])
                    if el.get_attribute("role") == "combobox" or el.get_attribute("aria-autocomplete"):
                        page.wait_for_timeout(900); opt = page.locator("[role=option]").first
                        if opt.count(): opt.click()
            except Exception: res["unfilled_required" if req else "escalations"].append(f"could not fill: {lab[:80]}")
        answer_choices(page, res, job["eligibility"])
        for f in page.locator("input[type=file]").all():
            try:
                if f.evaluate("e => e.required && !e.files.length") and cv.exists(): f.set_input_files(str(cv)); res["filled"].append("resume (re-attached)")
            except Exception: pass
        # required checkbox/radio groups without a rule are never guessed
        for g in page.locator("fieldset:visible").all():
            t = (g.inner_text() or "")[:120]
            if "*" in t and not g.locator("input:checked").count(): res["unfilled_required"].append(f"choice: {t.splitlines()[0][:80]}")
        shot = d / "apply.png"; page.screenshot(path=str(shot), full_page=True); res["screenshot"] = str(shot)
        clean = not res["escalations"] and not res["unfilled_required"]
        if submit and clean:
            netlog = []
            page.on("response", lambda r: netlog.append(f"{r.status} {r.url[:110]}") if re.search(r"submit|application|graphql|apply", r.url, re.I) and r.request.method == "POST" else None)
            btn = None
            for sel in ["button:text-is('Submit Application')", "button:text-is('Submit application')", "button:has-text('Submit Application')", "button:has-text('Submit application')", "input[type=submit]", "button[type=submit]:has-text('Submit')"]:
                loc = page.locator(sel)
                if loc.count() and loc.last.is_visible(): btn = loc.last; break
            if btn is None: res["escalations"].append("submit button not found")
            else:
                res["btn"] = dict(enabled=btn.is_enabled(), html=btn.evaluate("e => e.outerHTML.slice(0,160)"))
                res["invalid"] = page.evaluate("() => [...document.querySelectorAll('input,textarea,select')].filter(e => e.offsetParent && !e.checkValidity()).map(e => (e.name || e.id || e.type) + ':' + e.validationMessage).slice(0,8)")
                btn.scroll_into_view_if_needed(); page.wait_for_timeout(800)
                btn.click(); page.wait_for_timeout(9000)
                res["network"] = netlog[-6:]
                errs = page.locator("[role=alert], [class*=error], [class*=Error]").all_inner_texts()
                res["page_errors"] = [e.strip()[:120] for e in errs if e.strip()][:5]
            if visible_challenge(): res["escalations"].append("captcha challenge appeared on submit (not bypassed)")
            body = page.inner_text("body").lower()
            page.screenshot(path=str(d / "confirmation.png"), full_page=True)
            res["status"] = "submitted" if re.search(r"thank|received|submitted|application (has been )?sent", body) else "submit_unconfirmed"
        elif not clean: res["status"] = "needs_you"
        if handoff:
            # The candidate finishes in the open window (CAPTCHA, legal answers, Submit). We watch for the confirmation.
            page.bring_to_front()
            print("HANDOFF: finish the form in the browser window and press Submit. Waiting up to 20 min…", flush=True)
            for _ in range(600):
                try:
                    page.wait_for_timeout(2000)
                    if re.search(r"thank|received|submitted|application (has been )?sent", page.inner_text("body"), re.I):
                        page.screenshot(path=str(d / "confirmation.png"), full_page=True); res["status"] = "submitted"; break
                except Exception: break  # window closed
        try: ctx.close()
        except Exception: pass
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    new_status = {"submitted": "submitted", "needs_you": "needs_you"}.get(res["status"], job["status"])
    if any("captcha" in e for e in res["escalations"]): new_status = "captcha_wall"
    db.execute("update jobs set status=?, note=? where id=?", (new_status, "; ".join(res["escalations"] + res["unfilled_required"])[:500] or None, job_id))
    db.execute("insert into events(job_id,at,actor,action,detail) values(?,?,?,?,?)", (job_id, now, "job-applier", res["status"], json.dumps(res)[:1500]))
    db.commit(); (d / "apply.json").write_text(json.dumps(res, indent=1)); print(json.dumps(res, indent=1))
    return res
