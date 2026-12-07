"""
Google Jobs alert bot (free tier)
---------------------------------
Each run makes ONE Google Jobs search through SerpApi (free plan: 250 searches/month),
rotating through the searches in config.json. It keeps jobs that:
  - come from a company on your watchlist (if only_watchlist is true)
  - match your location, title and 1-3 years experience rules
  - you have not been sent before
and emails you the new ones.

Secrets needed (GitHub -> Settings -> Secrets and variables -> Actions):
  SERPAPI_KEY, EMAIL_ADDRESS, EMAIL_APP_PASSWORD, EMAIL_TO
"""
import datetime
import json
import os
import re
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.mime.text import MIMEText
from pathlib import Path

HERE = Path(__file__).parent
CONFIG = json.loads((HERE / "config.json").read_text())
STATE_FILE = HERE / "state.json"          # remembers seen jobs, rotation and monthly usage


# ---------------- state ----------------
def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"seen": [], "next_query": 0, "month": "", "searches_this_month": 0}


def save_state(state):
    state["seen"] = state["seen"][-5000:]   # keep the file small
    STATE_FILE.write_text(json.dumps(state, indent=1))


# ---------------- search ----------------
def search_google_jobs(query):
    key = os.environ.get("SERPAPI_KEY", "").strip()
    if not key:
        sys.exit("SERPAPI_KEY secret is missing. Add your free SerpApi key in GitHub secrets.")
    params = {"engine": "google_jobs", "q": query, "hl": "en", "gl": "in",
              "google_domain": "google.co.in", "api_key": key}
    url = "https://serpapi.com/search.json?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "personal-job-alert-bot"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="ignore")[:300]
        raise RuntimeError(f"SerpApi error {e.code}: {body}")
    if data.get("error") and "hasn't returned any results" not in data["error"]:
        raise RuntimeError(f"SerpApi: {data['error']}")
    jobs = []
    for j in data.get("jobs_results", []):
        apply_links = [a.get("link") for a in j.get("apply_options", []) if a.get("link")]
        ext = j.get("detected_extensions") or {}
        jobs.append({
            "id": j.get("job_id") or f"{j.get('company_name')}|{j.get('title')}|{j.get('location')}",
            "title": j.get("title", ""),
            "company": j.get("company_name", ""),
            "location": j.get("location", ""),
            "via": j.get("via", ""),
            "posted": ext.get("posted_at", ""),
            "description": j.get("description", ""),
            "url": apply_links[0] if apply_links else j.get("share_link", ""),
        })
    return jobs


# ---------------- filters ----------------
def watchlist_name(company):
    c = " " + re.sub(r"[^a-z0-9&'.\- ]", " ", company.lower()) + " "
    for name, aliases in CONFIG["watchlist"].items():
        for a in aliases:
            if re.search(r"(?<![a-z0-9])" + re.escape(a.lower()) + r"(?![a-z0-9])", c):
                return name
    return None


YEARS_RANGE = re.compile(r"(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\s*\+?\s*(?:years|yrs)", re.I)
YEARS_MIN = re.compile(r"(?:minimum|at least|min\.?)\s*(?:of\s*)?(\d{1,2})\s*\+?\s*(?:years|yrs)"
                       r"|(\d{1,2})\s*\+\s*(?:years|yrs)", re.I)


def experience_ok(job):
    exp = CONFIG.get("experience")
    if not exp:
        return True
    lo, hi = exp.get("min", 0), exp.get("max", 99)
    if any(w.lower() in job["title"].lower() for w in exp.get("senior_title_words", [])):
        return False
    text = job.get("description", "")
    for a, b in YEARS_RANGE.findall(text):
        a, b = int(a), int(b)
        if a <= b <= 30:
            return a <= hi and b >= lo
    for a, b in YEARS_MIN.findall(text):
        need = int(a or b)
        if need <= 30:
            return need <= hi
    return True


def keep(job):
    title, loc = job["title"].lower(), job["location"].lower()
    if any(w.lower() in title for w in CONFIG.get("exclude_words", [])):
        return False
    locs = CONFIG.get("locations", [])
    if locs and not any(l.lower() in loc for l in locs):
        return False
    job["watch"] = watchlist_name(job["company"])
    if CONFIG.get("only_watchlist", True) and not job["watch"]:
        return False
    return experience_ok(job)


# ---------------- email ----------------
def send_email(new_jobs, query, usage):
    sender = os.environ.get("EMAIL_ADDRESS", "").strip()
    password = os.environ.get("EMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    to = (os.environ.get("EMAIL_TO") or sender).strip()
    if not sender or len(password) != 16:
        sys.exit("EMAIL_ADDRESS / EMAIL_APP_PASSWORD secrets are missing or wrong "
                 f"(password length {len(password)}, expected 16).")
    lines = [f"{len(new_jobs)} new job(s) at your watchlist companies\n"]
    for j in new_jobs:
        star = "★ " if j.get("watch") else ""
        lines.append(f"{star}{j['title']}\n  {j['company']} | {j['location']} | {j['posted']} | via {j['via']}"
                     f"\n  {j['url']}\n")
    lines.append(f"\nSearch used: {query}\nSerpApi searches this month: {usage}/"
                 f"{CONFIG.get('monthly_search_limit', 240)}")
    msg = MIMEText("\n".join(lines))
    msg["Subject"] = f"[Google Jobs] {len(new_jobs)} new: " + ", ".join(
        sorted({j['company'] for j in new_jobs}))[:120]
    msg["From"], msg["To"] = sender, to
    last = None
    for mode in ("ssl", "tls"):
        try:
            s = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) if mode == "ssl" \
                else smtplib.SMTP("smtp.gmail.com", 587, timeout=30)
            with s:
                if mode == "tls":
                    s.starttls()
                s.login(sender, password)
                s.send_message(msg)
            return
        except smtplib.SMTPAuthenticationError as e:
            sys.exit(f"Gmail rejected the login: {e.smtp_code} {e.smtp_error!r}")
        except (smtplib.SMTPException, OSError) as e:
            last = e
            time.sleep(5)
    sys.exit(f"Could not send email: {last}")


# ---------------- main ----------------
def main():
    state = load_state()
    month = datetime.date.today().strftime("%Y-%m")
    if state.get("month") != month:
        state["month"], state["searches_this_month"] = month, 0
    limit = CONFIG.get("monthly_search_limit", 240)
    if state["searches_this_month"] >= limit:
        print(f"Monthly free limit reached ({limit}). Skipping until next month.")
        save_state(state)
        return

    queries = CONFIG["queries"]
    i = state.get("next_query", 0) % len(queries)
    query = queries[i]
    first_run = not state["seen"]

    jobs = search_google_jobs(query)
    state["searches_this_month"] += 1
    state["next_query"] = i + 1
    save_state(state)                      # record usage even if the email step fails

    matched = [j for j in jobs if keep(j)]
    seen = set(state["seen"])
    new = [j for j in matched if j["id"] not in seen]
    print(f"Search: {query}\nGoogle Jobs returned {len(jobs)}, kept {len(matched)}, new {len(new)}. "
          f"Searches this month: {state['searches_this_month']}/{limit}")
    for j in new:
        print(f"  NEW: {j['title']} | {j['company']} | {j['location']} | {j['url']}")

    if new and not (first_run and CONFIG.get("skip_first_run", False)):
        send_email(new, query, state["searches_this_month"])
        print("Email sent.")
    state["seen"].extend(j["id"] for j in matched)
    save_state(state)


if __name__ == "__main__":
    main()
