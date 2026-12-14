#!/usr/bin/env python3
"""Local web interface for tracking applications: dashboard, pipeline, ghosting.

Serves one page on http://127.0.0.1 (never another interface) that reads and
edits the same files the commands use:

  job_search_tracker.csv       applications (written by /apply, /outcome, /gmail-sync)
  job_scraper/seen_jobs.json   jobs found by /scrape and scored by /rank (read-only here)

Classification follows /outcome's rules: days quiet count from the row's `date`
or the latest dated entry in `notes`, whichever is more recent; follow-ups are
the `followed up YYYY-MM-DD` markers in `notes`. An `applied` row quiet for the
ghost threshold (default 21 days, adjustable in the page) reads as ghosted; a
row the user resolved as `no_response` is ghosted for good.

Writes keep the tracker's shape: the existing header is preserved, no field is
ever quoted, and commas, double quotes and line breaks are stripped from
values (the rule tests/test_tracker_notes_csv_safe.py documents). Every status
change appends a dated note, so the timeline survives in the CSV itself.

Usage:
  python3 tools/tracker_app.py [--port 8765] [--no-browser]
  python3 tools/tracker_app.py --tracker PATH --seen PATH   (alternate files)
"""

import argparse
import base64
import os
import csv
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import webbrowser
from datetime import date
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rank_state import STATE, TRACKER, norm  # noqa: E402
import github_import  # noqa: E402
import job_finder  # noqa: E402
import outreach  # noqa: E402
import batch  # noqa: E402
import gmail_drafts  # noqa: E402
import hunter  # noqa: E402
import profile_store as ps  # noqa: E402
import auto_apply as aa  # noqa: E402
import subprocess  # noqa: E402

PAGE = Path(__file__).resolve().parent / "tracker_app.html"

HEADER = [
    "date", "company", "sector", "role", "role_type", "channel", "status",
    "contact_person", "fit_rating", "notes", "cv_file", "cover_letter_file",
    "source", "deadline",
]

# /outcome's Tracker status vocabulary. Legacy space spellings are read, never written.
STATUSES = ("drafted", "applied", "interview", "offer", "hired", "rejected",
            "no_response", "offer_declined", "withdrawn")
LEGACY = {"no response": "no_response", "offer declined": "offer_declined"}
FINAL = {"hired", "rejected", "no_response", "offer_declined", "withdrawn"}
RESPONDED = {"interview", "offer", "hired", "rejected", "offer_declined"}

FOLLOWUP_DAYS = 10  # /outcome Step 2b default
MAX_FOLLOWUPS = 2
DEFAULT_GHOST_DAYS = 21

ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
FOLLOWED_UP = re.compile(r"followed up (\d{4}-\d{2}-\d{2})")

PORTALS = (
    ("linkedin.com", "LinkedIn"),
    ("welcometothejungle.com", "Welcome to the Jungle"),
    ("indeed.", "Indeed"),
    ("hellowork.com", "HelloWork"),
    ("free-work.com", "Free-Work"),
    ("apec.fr", "APEC"),
    ("francetravail.fr", "France Travail"),
    ("jobteaser.com", "JobTeaser"),
    ("stationf.co", "Station F"),
)
PORTAL_KEYS = {
    "linkedin-search": "LinkedIn", "linkedin": "LinkedIn",
    "welcometothejungle": "Welcome to the Jungle", "wttj": "Welcome to the Jungle",
    "indeed": "Indeed", "hellowork": "HelloWork", "francetravail": "France Travail", "france-travail": "France Travail",
    "free-work-search": "Free-Work", "free-work": "Free-Work", "freework": "Free-Work",
    "freehire-search": "freehire", "freehire": "freehire",
}


# --- tracker file -----------------------------------------------------------

def clean_field(value) -> str:
    """A value safe to write unquoted: no commas, double quotes or line breaks."""
    text = str(value if value is not None else "")
    text = re.sub(r"[\r\n]+", " ", text).replace('"', "").replace(",", ";")
    return text.strip()


def read_tracker(path: Path) -> tuple[list[str], list[dict], str]:
    """Return (header, rows, version). A missing file is an empty tracker."""
    if not path.is_file():
        return list(HEADER), [], ""
    raw = path.read_bytes()
    version = hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")  # a spreadsheet's plain "CSV" save
    reader = csv.reader(text.splitlines())
    header = next(reader, None) or list(HEADER)
    header = [h.strip() for h in header]
    rows = []
    for values in reader:
        if not any(v.strip() for v in values):
            continue
        # Rows from before `deadline` existed have one field fewer: pad, never drop.
        row = {h: (values[i].strip() if i < len(values) else "") for i, h in enumerate(header)}
        rows.append(row)
    return header, rows, version


def write_tracker(path: Path, header: list[str], rows: list[dict]) -> str:
    """Atomically rewrite the tracker under its existing header; return the new version."""
    lines = [",".join(header)]
    for row in rows:
        lines.append(",".join(clean_field(row.get(h, "")) for h in header))
    data = ("\n".join(lines) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tracker-", suffix=".csv")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return hashlib.sha256(data).hexdigest()


# --- classification -----------------------------------------------------------

def canonical_status(value: str) -> str:
    v = (value or "").strip().lower()
    return LEGACY.get(v, v)


def parse_day(value: str):
    try:
        return date.fromisoformat((value or "").strip()[:10])
    except ValueError:
        return None


def portal_of(source: str, channel: str = "") -> str:
    host = urlsplit(source).netloc.lower() if (source or "").startswith("http") else ""
    for needle, name in PORTALS:
        if needle in host:
            return name
    if host:
        return host.removeprefix("www.")
    return PORTAL_KEYS.get((channel or "").strip().lower(), (channel or "").strip() or "Other")


def derive(row: dict, today: date, ghost_days: int) -> dict:
    status = canonical_status(row.get("status", ""))
    notes = row.get("notes", "")
    applied_on = parse_day(row.get("date", ""))
    note_days = [d for d in (parse_day(m) for m in ISO_DATE.findall(notes)) if d]
    last = max([d for d in [applied_on, *note_days] if d], default=None)
    days_quiet = (today - last).days if last else None
    followups = len(FOLLOWED_UP.findall(notes))
    reached_interview = status in {"interview", "offer", "hired", "offer_declined"} or bool(
        re.search(r"\binterview\b", notes, re.IGNORECASE)
    )

    if status == "drafted":
        response = "not_sent"
    elif status in RESPONDED:
        response = "responded"
    elif status == "withdrawn":
        response = "withdrawn"
    elif status == "no_response":
        response = "ghosted"
    elif status == "applied" and days_quiet is not None and days_quiet >= ghost_days:
        response = "ghosted"
    elif status == "applied":
        response = "waiting"
    else:
        response = "unknown"

    followup_due = (
        status == "applied"
        and days_quiet is not None
        and days_quiet >= FOLLOWUP_DAYS
        and followups < MAX_FOLLOWUPS
    )
    deadline = parse_day(row.get("deadline", ""))
    return {
        "status": status,
        "known_status": status in STATUSES,
        "final": status in FINAL,
        "response": response,
        "applied_on": applied_on.isoformat() if applied_on else None,
        "last_activity": last.isoformat() if last else None,
        "days_quiet": days_quiet,
        "followups": followups,
        "followup_due": followup_due,
        "reached_interview": reached_interview,
        "portal": portal_of(row.get("source", ""), row.get("channel", "")),
        "deadline_days": (deadline - today).days if deadline else None,
    }


# --- scraped opportunities ---------------------------------------------------------

def read_opportunities(path: Path, applied_pairs: set) -> list[dict]:
    """Jobs /scrape found and /rank scored that are not in the tracker yet."""
    if not path.is_file():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    seen = doc.get("seen") if isinstance(doc, dict) and "seen" in doc else doc
    if not isinstance(seen, dict):
        return []
    out = []
    for key, e in seen.items():
        if not isinstance(e, dict) or e.get("status") not in ("new", "ranked", "unreachable"):
            continue
        if (norm(e.get("company")), norm(e.get("title"))) in applied_pairs:
            continue
        url = e.get("url") if isinstance(e.get("url"), str) else ""
        portal = PORTAL_KEYS.get(str(e.get("portal") or "").lower()) or portal_of(url, str(e.get("portal") or ""))
        out.append({
            "key": key,
            "title": e.get("title") or "",
            "company": e.get("company") or "",
            "location": e.get("location") if isinstance(e.get("location"), str) else "",
            "url": url if url.startswith("http") else "",
            "portal": portal,
            "first_seen": e.get("first_seen") or "",
            "posted_date": e.get("posted_date") or "",
            "deadline": e.get("deadline") or "",
            "status": e.get("status"),
            "fit": e.get("fit") or "",
            "score": e.get("rank_score"),
            "verdict": e.get("rank_verdict") or "",
        })
    # Scored jobs first, best score first; unscored ones after, by /scrape's
    # quick fit (high, medium, low), newest posting first within each.
    scored = sorted((o for o in out if isinstance(o["score"], (int, float))), key=lambda o: -o["score"])
    unscored = [o for o in out if not isinstance(o["score"], (int, float))]
    unscored.sort(key=lambda o: str(o["posted_date"] or o["first_seen"]), reverse=True)
    unscored.sort(key=lambda o: {"high": 0, "medium": 1}.get(o["fit"], 2))
    return scored + unscored


def snapshot(tracker: Path, seen: Path, today: date, ghost_days: int, profile_dir: Path | None = None) -> dict:
    header, rows, version = read_tracker(tracker)
    apps = []
    for i, row in enumerate(rows):
        apps.append({"index": i, "row": {h: row.get(h, "") for h in HEADER}, **derive(row, today, ghost_days)})
    pairs = {(norm(r.get("company")), norm(r.get("role"))) for r in rows if norm(r.get("company"))}
    return {
        "today": today.isoformat(),
        "ghost_days": ghost_days,
        "followup_days": FOLLOWUP_DAYS,
        "statuses": list(STATUSES),
        "version": version,
        "tracker_exists": tracker.is_file(),
        "applications": apps,
        "opportunities": with_match(read_opportunities(seen, pairs), profile_dir),
    }


def with_match(opps: list[dict], profile_dir: Path | None) -> list[dict]:
    """Score each opportunity's title against the profile (best first) and link CVs built for it."""
    if profile_dir:
        cvs = {}
        for cv in reversed(ps.list_tailored(profile_dir)):  # oldest first, so the newest wins
            if cv.get("opportunity"):
                cvs[cv["opportunity"]] = {"id": cv["id"], "coverage": cv["coverage"]}
        for o in opps:
            o["cv"] = cvs.get(o["key"])
    profile = ps.load_profile(profile_dir) if profile_dir else None
    if not profile or not ps.has_content(profile):
        return opps
    terms, targets = ps.profile_terms(profile), ps.target_words(profile)
    for o in opps:
        m = ps.match_job(terms, targets, o["title"])
        o["match"], o["match_terms"] = m["score"], m["matched"]
    return sorted(opps, key=lambda o: (-(o.get("match") or 0), -(o["score"] or 0)))


# --- edits ---------------------------------------------------------------------

class Conflict(Exception):
    """The tracker changed on disk since the page loaded it."""


def apply_edit(tracker: Path, version: str, action: str, payload: dict, today: date) -> str:
    header, rows, current = read_tracker(tracker)
    if version != current:
        raise Conflict("the tracker changed since this page loaded it - reload and retry")
    stamp = today.isoformat()

    def target() -> dict:
        i = payload.get("index")
        if not isinstance(i, int) or not 0 <= i < len(rows):
            raise ValueError("no such application")
        row = rows[i]
        # Guard against a row that moved: the page names the row it means.
        if norm(row.get("company")) != norm(payload.get("company")) or norm(row.get("role")) != norm(payload.get("role")):
            raise Conflict("that application is no longer at this position - reload and retry")
        return row

    def add_note(row: dict, note: str) -> None:
        note = clean_field(note)
        if note:
            row["notes"] = f"{row['notes']} | {note}" if row.get("notes") else note

    if action == "add":
        company, role = clean_field(payload.get("company")), clean_field(payload.get("role"))
        if not company or not role:
            raise ValueError("company and role are required")
        status = canonical_status(payload.get("status") or "applied")
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        row = {h: "" for h in header}
        row.update({
            "date": clean_field(payload.get("date")) or stamp,
            "company": company,
            "role": role,
            "sector": clean_field(payload.get("sector")),
            "channel": clean_field(payload.get("channel")) or "online",
            "status": status,
            "contact_person": clean_field(payload.get("contact_person")),
            "source": clean_field(payload.get("source")),
            "deadline": clean_field(payload.get("deadline")),
            "notes": clean_field(payload.get("notes")),
            "cv_file": clean_field(payload.get("cv_file")),
        })
        if row["date"] and not parse_day(row["date"]):
            raise ValueError("date must be YYYY-MM-DD")
        rows.append(row)
    elif action == "status":
        row = target()
        status = canonical_status(payload.get("status"))
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        if canonical_status(row.get("status")) != status:
            row["status"] = status
            add_note(row, f"{status.replace('_', ' ')} {stamp}")
    elif action == "note":
        row = target()
        text = clean_field(payload.get("note"))
        if not text:
            raise ValueError("note is empty")
        add_note(row, f"{text} ({stamp})")
    elif action == "followup":
        row = target()
        add_note(row, f"followed up {stamp}")
    elif action == "contact":
        row = target()
        row["contact_person"] = clean_field(payload.get("contact_person"))
    else:
        raise ValueError(f"unknown action {action!r}")
    return write_tracker(tracker, header, rows)


# --- HTTP ------------------------------------------------------------------------

MAX_JSON = 64_000
MAX_UPLOAD_JSON = 15 * 1024 * 1024  # base64 of a 10 MB CV
UPLOAD_PATHS = {"/api/profile/import", "/api/profile/photo"}


class SearchJob:
    """The one profile search that may run at a time, polled by the page."""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"running": False, "message": "", "result": None, "error": None}

    def start(self, fn) -> bool:
        with self.lock:
            if self.state["running"]:
                return False
            self.state = {"running": True, "message": "Starting", "result": None, "error": None}

        def progress(msg):
            with self.lock:
                self.state["message"] = msg

        def work():
            try:
                result = fn(progress)
                with self.lock:
                    self.state.update(running=False, message="Done", result=result)
            except Exception as exc:  # reported to the page, never swallowed
                with self.lock:
                    self.state.update(running=False, message="Failed", error=str(exc))

        threading.Thread(target=work, daemon=True).start()
        return True

    def status(self) -> dict:
        with self.lock:
            return dict(self.state)


AUTO_APPLY = Path(__file__).resolve().parent / "auto_apply.py"
APPLIED_STATUSES = {"submitted", "submitted_unconfirmed"}


class ApplyQueue:
    """Applications run one at a time: they share one saved Chrome profile (profile/browser/)."""

    def __init__(self, run_one):
        self.lock = threading.Lock()
        self.queue: list[tuple[str, str, bool]] = []
        self.current = None
        self.results: dict[str, dict] = {}
        self.thread = None
        self.run_one = run_one

    def busy(self) -> bool:
        with self.lock:
            return bool(self.current or self.queue)

    def add(self, items: list[tuple[str, str, bool]]) -> int:
        with self.lock:
            known = {k for k, _, _ in self.queue} | ({self.current} if self.current else set())
            added = 0
            for item in items:
                if item[0] not in known:
                    self.queue.append(item)
                    self.results[item[0]] = {"status": "queued"}
                    known.add(item[0])
                    added += 1
            if not (self.thread and self.thread.is_alive()):
                self.thread = threading.Thread(target=self._work, daemon=True)
                self.thread.start()
            return added

    def _work(self) -> None:
        while True:
            with self.lock:
                if not self.queue:
                    self.current = None
                    return
                key, url, submit = self.queue.pop(0)
                self.current = key
                self.results[key] = {"status": "running"}
            try:
                res = self.run_one(key, url, submit)
            except Exception as exc:  # reported to the page, never swallowed
                res = {"status": "error", "why": str(exc)[:300]}
            with self.lock:
                self.results[key] = res

    def stop(self) -> None:
        with self.lock:
            for key, _, _ in self.queue:
                self.results[key] = {"status": "cancelled"}
            self.queue.clear()

    def status(self) -> dict:
        with self.lock:
            return {"running": bool(self.current or self.queue), "current": self.current,
                    "queued": [k for k, _, _ in self.queue], "results": dict(self.results)}


SHOT_NAME = re.compile(r"^[A-Za-z0-9._-]{1,200}\.png$")
RETRY_WHY = ("The AI was not available (Claude not logged in / unreachable) - this offer will be tried again "
             "by the next Apply to N run.")
# "sent" only when the site showed its confirmation page: an unconfirmed click is never counted as sent.
APPLIED_GROUP = {"submitted": "sent", "submitted_unconfirmed": "unconfirmed", "filled": "needs_you", "needs_you": "needs_you",
                 "login_needed": "needs_you", "blocked": "blocked", "no_form": "blocked", "easy_apply": "skipped",
                 "skipped_linkedin": "skipped", "sms_code": "skipped", "not_wanted": "skipped", "expired": "closed", "error": "needs_you", "cancelled": "skipped"}


def applied_rows(profile_dir: Path) -> list[dict]:
    """One row per job auto-apply worked on (profile/auto_apply/log.jsonl): its latest outcome, first and
    last attempt, how many attempts, and the proof screenshot. Dry runs are tests, not applications."""
    import apply_batch
    path = profile_dir / "auto_apply" / "log.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    jobs: dict[str, dict] = {}
    for line in lines:
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(e, dict) or e.get("status") in (None, "dry_run"):
            continue
        key = e.get("key") or e.get("url") or ""
        if not key:
            continue
        row = jobs.get(key) or {"key": key, "first": e.get("date", ""), "attempts": 0}
        row["attempts"] += 1
        sent_before = row.get("group") == "sent"
        shot = Path(str(e.get("screenshot") or "")).name
        form = str(e.get("form") or "")
        row.update({
            "company": e.get("company") or row.get("company", ""), "title": e.get("title") or row.get("title", ""),
            "url": e.get("url") or row.get("url", ""), "date": e.get("date", row.get("date", "")),
            "status": e.get("status"), "group": APPLIED_GROUP.get(e.get("status"), "needs_you"),
            "language": e.get("language") or row.get("language", ""),
            "cv": Path(str(e.get("cv") or "")).name or row.get("cv", ""),
            "site": urlsplit(form or e.get("url") or "").hostname or row.get("site", ""), "form": form,
            "why": e.get("why", ""), "left": (e.get("left") or [])[:8],
            "screenshot": shot if SHOT_NAME.match(shot) else row.get("screenshot", ""),
        })
        if apply_batch.ai_failure(e):  # nothing about the offer: the AI was down; the next batch retries it
            row.update(group="retry", left=[],
                       why=RETRY_WHY)
        if sent_before and row["group"] != "sent":  # a later re-run never hides an application that went out
            row.update(group="sent", status="submitted")
        jobs[key] = row
    return sorted(jobs.values(), key=lambda r: (r.get("date", ""), r.get("first", "")), reverse=True)


def run_auto_apply(url: str, submit: bool, profile_dir: Path) -> dict:
    """One tools/auto_apply.py run; its last `RESULT {...}` line is the outcome."""
    cmd = [sys.executable, str(AUTO_APPLY), url, "--submit" if submit else "--no-submit", "--profile-dir", str(profile_dir)]
    if in_docker():
        cmd.append("--headless")  # no screen in a container: the headless browser does the whole run
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"status": "error", "why": "gave up after 30 minutes"}
    for line in reversed(done.stdout.splitlines()):
        if line.startswith("RESULT "):
            try:
                return json.loads(line[7:])
            except json.JSONDecodeError:
                break
    return {"status": "error", "why": (done.stderr or done.stdout or "auto_apply failed").strip()[-300:]}


def in_docker() -> bool:
    return Path("/.dockerenv").exists() or os.environ.get("AJA_IN_DOCKER") == "1"


def make_handler(tracker: Path, seen: Path, token: str, port_ref: dict, lock: threading.Lock,
                 profile_dir: Path = ps.PROFILE_DIR):
    search_job = SearchJob()
    batch_job = SearchJob()

    def apply_one(key: str, url: str, submit: bool, res: dict | None = None) -> dict:
        """Run auto_apply (unless `res` is given) and record the outcome on the job and in the tracker."""
        if res is None:
            res = run_auto_apply(url, submit, profile_dir)
        status = res.get("status", "error")
        record = load_outreach(key)
        record["auto_apply"] = {"status": status, "on": date.today().isoformat(), "why": res.get("why", ""),
                                "form": res.get("form", ""), "left": (res.get("left") or [])[:12]}
        import apply_batch
        if apply_batch.ai_failure({**res, "status": status}):  # the AI was down: nothing about this job
            record["auto_apply"].update(status="retry", left=[], why=RETRY_WHY)
        if status in APPLIED_STATUSES and not record.get("sent"):
            try:
                opp = find_opportunity(key)
            except ValueError:  # no longer in the opportunities list: the job record has what is needed
                opp = {"company": record.get("company", ""), "title": record.get("title", ""), "url": url}
            with lock:
                version = read_tracker(tracker)[2]
                apply_edit(tracker, version, "add", {
                    "company": opp["company"], "role": opp["title"], "status": "applied", "channel": "auto-apply",
                    "source": opp["url"], "deadline": opp.get("deadline") or "",
                    "notes": f"applied via auto-apply {date.today().isoformat()}"
                             + ("" if status == "submitted" else " (no confirmation page seen - check your inbox)"),
                    "cv_file": f"profile/{record['pdf']}" if record.get("pdf") else "",
                }, date.today())
            record["sent"] = {"to": "application form", "on": date.today().isoformat()}
        save_outreach(key, record)
        return record["auto_apply"]

    apply_queue = ApplyQueue(apply_one)
    n_batch = {"job": None}  # the running "Apply to N jobs" (tools/apply_batch.py), if any

    def start_n_batch(count: int, order: str = "newest") -> dict:
        import apply_batch
        if apply_queue.busy() or (n_batch["job"] and n_batch["job"].status()["running"]):
            raise ValueError("Applications are already running - wait for them or press Stop")
        ok, why = ps.claude_ready()
        if not ok:  # every form needs Claude: refuse now instead of failing on each job
            raise ValueError(why)
        if not 1 <= count <= 50:
            raise ValueError("Pick between 1 and 50 jobs")
        job = apply_batch.Batch(count, profile_dir, order="match" if order == "match" else "newest")
        # Same record-keeping as the Send list's Apply, with live steps and an instant Stop.
        job.runner = lambda j: apply_one(j["key"], j["url"], True,
                                         apply_batch.run_one(j["url"], on_line=job.on_line, cancel=job.cancelled))
        n_batch["job"] = job
        threading.Thread(target=job.run, kwargs={"log": lambda *_: None}, daemon=True).start()
        return job.status()
    profile_lock = threading.Lock()
    github_cache = {}  # username -> repos fetched by /api/github/repos

    def find_opportunity(key: str) -> dict:
        _, rows, _ = read_tracker(tracker)
        pairs = {(norm(r.get("company")), norm(r.get("role"))) for r in rows if norm(r.get("company"))}
        for o in read_opportunities(seen, pairs):
            if o["key"] == key:
                return o
        for o in read_opportunities(seen, set()):  # already applied: still viewable
            if o["key"] == key:
                return o
        raise ValueError("that job is no longer in the opportunities list")

    def job_view(key: str) -> dict:
        """The opportunity, its outreach record and the tailored CV's skill coverage."""
        opp = find_opportunity(key)
        opp = (with_match([opp], profile_dir) or [opp])[0]
        rec = load_outreach(key)
        cv = ps.load_tailored(rec["cv_id"], profile_dir) if rec.get("cv_id") else None
        if cv is None:
            item = next((t for t in ps.list_tailored(profile_dir) if t.get("opportunity") == key), None)
            cv = ps.load_tailored(item["id"], profile_dir) if item else None
        pdf_ok = bool(cv and (profile_dir / "tailored" / f"{cv['id']}.pdf").is_file())
        return {
            "opp": opp,
            "contacts": rec.get("contacts"),
            "site": rec.get("site") or rec.get("company_url"),
            "site_note": rec.get("site_note"),
            "draft": rec.get("draft"),
            "sent": rec.get("sent"),
            "gmail_draft": rec.get("gmail_draft"),
            "hunter": rec.get("hunter"),
            "hiring_team": rec.get("hiring_team"),
            "find_person": rec.get("find_person"),
            "hunter_ready": hunter.api_key() is not None,
            "posting": rec.get("posting") or "",
            "cv": {k: cv.get(k) for k in ("id", "coverage", "matched", "missing", "terms_total", "polished", "language",
                                          "from_title")} | {"pdf": pdf_ok} if cv else None,
            "prepared": bool(cv) and rec.get("contacts") is not None,
        }

    def send_list(full: bool = False) -> list[dict]:
        records = batch.Store(profile_dir).all()
        rows = []
        for r in records.values():
            if not r.get("cv_id"):
                continue
            row = {k: r.get(k) for k in ("key", "company", "title", "url", "portal", "match", "cv_id", "coverage",
                                         "from_title", "pdf", "contacts", "site", "site_note", "draft", "sent", "prepared",
                                         "auto_apply")}
            rows.append(row)
        rows.sort(key=lambda r: (not r.get("contacts"), -(r.get("match") or 0)))
        return rows

    def outreach_path(key: str) -> Path:
        safe = re.sub(r"[^a-z0-9_-]", "-", key.lower())[:120] or "job"
        return profile_dir / "outreach" / f"{safe}.json"

    def load_outreach(key: str) -> dict:
        path = outreach_path(key)
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def save_outreach(key: str, record: dict) -> None:
        ps._atomic_write(outreach_path(key), json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8"))

    def build_cv(profile: dict, posting: str, body: dict, opp: dict | None) -> dict:
        cv = ps.tailor(profile, posting, str(body.get("job_title") or (opp or {}).get("title") or ""),
                       str(body.get("company") or (opp or {}).get("company") or ""),
                       max_bullets=int(body.get("max_bullets") or 4), max_projects=int(body.get("max_projects") or 3),
                       include_photo=bool(body.get("include_photo", True)))
        if str(body.get("headline") or "").strip():
            cv["basics"]["headline"] = str(body["headline"]).strip()
        if opp:
            cv["opportunity"] = {"key": opp["key"], "url": opp["url"], "portal": opp["portal"]}
        if body.get("polish"):
            cv = ps.polish(cv, profile, int(body.get("max_bullets") or 4))
        return ps.save_tailored(cv, profile_dir)

    class Handler(BaseHTTPRequestHandler):
        server_version = "tracker-app"

        def log_message(self, fmt, *args):  # quiet by default
            pass

        def _host_ok(self) -> bool:
            # Refuse DNS-rebinding: only our own loopback names may address us.
            host = (self.headers.get("Host") or "").lower()
            port = port_ref["port"]
            return host in {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _profile_payload(self) -> dict:
            profile = ps.load_profile(profile_dir)
            return {
                "profile": profile,
                "has_content": ps.has_content(profile),
                "claude_available": ps.claude_path() is not None,
                "bun_available": job_finder.find_bun() is not None,
                "queries": ps.search_queries(profile) if ps.has_content(profile) else [],
                "tailored": ps.list_tailored(profile_dir),
            }

        def do_GET(self):
            if not self._host_ok():
                return self._json(HTTPStatus.FORBIDDEN, {"error": "bad host"})
            url = urlsplit(self.path)
            qs = parse_qs(url.query)
            if url.path == "/":
                html = PAGE.read_text(encoding="utf-8").replace("__TRACKER_TOKEN__", token)
                return self._send(HTTPStatus.OK, html.encode("utf-8"), "text/html; charset=utf-8")
            if url.path == "/api/data":
                try:
                    ghost = int(qs.get("ghost_days", [DEFAULT_GHOST_DAYS])[0])
                except ValueError:
                    ghost = DEFAULT_GHOST_DAYS
                ghost = min(max(ghost, 1), 365)
                return self._json(HTTPStatus.OK, snapshot(tracker, seen, date.today(), ghost, profile_dir))
            if url.path == "/api/profile":
                return self._json(HTTPStatus.OK, self._profile_payload())
            if url.path == "/api/search/status":
                return self._json(HTTPStatus.OK, search_job.status())
            if url.path == "/api/batch/status":
                return self._json(HTTPStatus.OK, batch_job.status())
            if url.path == "/api/apply/status":
                return self._json(HTTPStatus.OK, apply_queue.status())
            if url.path == "/api/apply/batch":
                import apply_batch
                job = n_batch["job"]
                return self._json(HTTPStatus.OK, {"batch": job.status() if job else None,
                                                  "available": len(apply_batch.candidates(profile_dir))})
            if url.path == "/api/apply/answers":
                return self._json(HTTPStatus.OK, {"answers": aa.load_answers(profile_dir), "keys": aa.ANSWER_KEYS,
                                                  "exists": (profile_dir / "answers.json").is_file()})
            if url.path == "/api/settings":
                cfg = gmail_drafts.load_config(profile_dir) or {}
                f = profile_dir / "daily" / "regions.json"
                try:
                    chosen = json.loads(f.read_text(encoding="utf-8")).get("regions") if f.is_file() else ["paris"]
                except (OSError, json.JSONDecodeError):
                    chosen = ["paris"]
                return self._json(HTTPStatus.OK, {"hunter": hunter.api_key() is not None, "gmail": cfg.get("address"),
                                                  "regions": chosen, "region_labels": job_finder.REGION_LABELS})
            if url.path == "/api/daily":
                reports = sorted((profile_dir / "daily").glob("20*.json"))
                latest = None
                if reports:
                    try:
                        latest = json.loads(reports[-1].read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        latest = None
                plist = Path.home() / "Library/LaunchAgents/com.aijobsearch.daily.plist"
                cfg = gmail_drafts.load_config(profile_dir)
                return self._json(HTTPStatus.OK, {"latest": latest, "scheduled": plist.is_file(),
                                                  "gmail": (cfg or {}).get("address"),
                                                  "gmail_waiting": len(gmail_drafts.pending(profile_dir))})
            if url.path == "/api/job":
                try:
                    return self._json(HTTPStatus.OK, job_view(str(qs.get("key", [""])[0])))
                except ValueError as exc:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            if url.path == "/api/sendlist":
                return self._json(HTTPStatus.OK, {"rows": send_list()})
            if url.path == "/api/applied":
                return self._json(HTTPStatus.OK, {"rows": applied_rows(profile_dir)})
            if url.path == "/api/shot":
                name = str(qs.get("name", [""])[0])
                shots = (profile_dir / "auto_apply" / "shots").resolve()
                target = (shots / name).resolve()
                if not SHOT_NAME.match(name) or target.parent != shots or not target.is_file():
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "no such screenshot"})
                return self._send(HTTPStatus.OK, target.read_bytes(), "image/png")
            if url.path == "/api/sendlist.csv":
                import csv as _csv, io as _io
                buf = _io.StringIO()
                w = _csv.writer(buf)
                w.writerow(["match", "company", "job", "email", "email_kind", "email_source", "cv_pdf", "posting", "subject", "body", "sent"])
                for r in send_list(full=True):
                    c = (r.get("contacts") or [{}])[0]
                    d = r.get("draft") or {}
                    w.writerow([r.get("match"), r.get("company"), r.get("title"), c.get("email", ""), c.get("kind", ""),
                                c.get("source", ""), str(profile_dir / r["pdf"]) if r.get("pdf") else "", r.get("url"),
                                d.get("subject", ""), d.get("body", ""), (r.get("sent") or {}).get("on", "")])
                self.send_response(HTTPStatus.OK)
                data = buf.getvalue().encode("utf-8-sig")
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="send-list.csv"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if url.path.startswith("/cv/") and url.path.endswith(".pdf"):
                cv_id = url.path[len("/cv/"):-len(".pdf")]
                pdf = profile_dir / "tailored" / f"{cv_id}.pdf"
                if not re.fullmatch(r"[a-z0-9-]+", cv_id) or not pdf.is_file():
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "no PDF for this CV yet"})
                if qs.get("download"):
                    # A file download named after the job, e.g. "CV Amine Kaoutar - Meritis - Developpeur Python.pdf".
                    meta = ps.load_tailored(cv_id, profile_dir) or {}
                    name = " - ".join(x for x in ("CV " + ((meta.get("basics") or {}).get("name") or "").strip(),
                                                  meta.get("company") or "", meta.get("job_title") or "") if x.strip())
                    import unicodedata  # accents out (safe header), capitals kept
                    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
                    name = re.sub(r"[^\w .,()-]+", "", name).strip()[:120] or "CV"
                    data = pdf.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Content-Disposition", f'attachment; filename="{name}.pdf"')
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                return self._send(HTTPStatus.OK, pdf.read_bytes(), "application/pdf")
            if url.path == "/profile/photo.png":
                photo = profile_dir / "photo.png"
                if not photo.is_file():
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "no photo"})
                return self._send(HTTPStatus.OK, photo.read_bytes(), "image/png")
            if url.path.startswith("/cv/"):
                cv = ps.load_tailored(url.path[len("/cv/"):], profile_dir)
                if cv is None:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "no such CV"})
                photo = "/profile/photo.png" if cv.get("photo") and (profile_dir / "photo.png").is_file() else None
                return self._send(HTTPStatus.OK, ps.render_cv(cv, photo).encode("utf-8"), "text/html; charset=utf-8")
            return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self):
            if not self._host_ok():
                return self._json(HTTPStatus.FORBIDDEN, {"error": "bad host"})
            # A page on another origin cannot set this header without a CORS
            # preflight we never answer, and cannot read the token.
            if not secrets.compare_digest(self.headers.get("X-Tracker-Token", ""), token):
                return self._json(HTTPStatus.FORBIDDEN, {"error": "bad token"})
            path = urlsplit(self.path).path
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length > (MAX_UPLOAD_JSON if path in UPLOAD_PATHS else MAX_JSON):
                    raise ValueError("request too large")
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("expected a JSON object")
                return self._route(path, body)
            except Conflict as exc:
                return self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
            except ps.ClaudeError as exc:
                return self._json(HTTPStatus.BAD_GATEWAY, {"error": f"Claude: {exc}"})
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        def _route(self, path: str, body: dict):
            if path == "/api/edit":
                with lock:
                    version = apply_edit(tracker, str(body.get("version", "")), str(body.get("action", "")),
                                         body.get("payload") or {}, date.today())
                return self._json(HTTPStatus.OK, {"ok": True, "version": version})

            if path == "/api/profile/save":
                with profile_lock:
                    current = ps.load_profile(profile_dir)
                    incoming = body.get("profile") or {}
                    incoming["photo"] = current["photo"]
                    incoming["source"] = current["source"]
                    ps.save_profile(incoming, profile_dir)
                return self._json(HTTPStatus.OK, self._profile_payload())

            if path == "/api/profile/import":
                try:
                    data = base64.b64decode(str(body.get("data") or ""), validate=True)
                except ValueError as exc:
                    raise ValueError("upload was not readable") from exc
                method = "claude" if body.get("method") == "claude" else "local"
                with profile_lock:
                    result = ps.import_cv(str(body.get("filename") or "cv"), data, method, profile_dir)
                return self._json(HTTPStatus.OK, {**self._profile_payload(), "warnings": result["warnings"]})

            if path == "/api/profile/photo":
                if body.get("remove"):
                    with profile_lock:
                        ps.remove_photo(profile_dir)
                else:
                    try:
                        data = base64.b64decode(str(body.get("data") or ""), validate=True)
                    except ValueError as exc:
                        raise ValueError("upload was not readable") from exc
                    with profile_lock:
                        ps.set_photo(data, profile_dir)
                return self._json(HTTPStatus.OK, self._profile_payload())

            if path == "/api/job-text":
                url = str(body.get("url") or "")
                text = job_finder.fetch_posting(url)
                return self._json(HTTPStatus.OK, {"text": text})

            if path == "/api/cv/tailor":
                profile = ps.load_profile(profile_dir)
                if not ps.has_content(profile):
                    raise ValueError("add your CV on the Profile tab first")
                posting = str(body.get("posting") or "")
                if len(posting.strip()) < 30:
                    raise ValueError("paste the job description (or fetch it) first")
                opp = find_opportunity(str(body["opportunity"])) if body.get("opportunity") else None
                cv = build_cv(profile, posting, body, opp)
                pdf = batch.render_pdf(cv, profile_dir)  # a real file to download, not just a page to print
                cv = ps.load_tailored(cv["id"], profile_dir) or cv  # render_pdf may have fitted it to one page
                return self._json(HTTPStatus.OK, {"cv": {**{k: v for k, v in cv.items() if k != "posting"},
                                                         "pdf": bool(pdf)},
                                                  "tailored": ps.list_tailored(profile_dir)})

            if path == "/api/cv/for-opportunity":
                profile = ps.load_profile(profile_dir)
                if not ps.has_content(profile):
                    raise ValueError("add your CV on the Profile tab first")
                opp = find_opportunity(str(body.get("key") or ""))
                details = job_finder.posting_details(opp["url"])
                posting = details["text"]
                from_title = len(posting.strip()) < 30
                if from_title:
                    # Unreadable page (Indeed blocks robots; some sites embed no job data):
                    # still build from the title so the button never dead-ends, and say so.
                    posting = f"{opp['title']}\n{opp['company']}"
                cv = build_cv(profile, posting, body, opp)
                pdf = batch.render_pdf(cv, profile_dir)
                record = load_outreach(opp["key"])
                record.update(key=opp["key"], company=opp["company"], title=opp["title"], url=opp["url"],
                              portal=opp["portal"], match=opp.get("match"), cv_id=cv["id"], coverage=cv.get("coverage"),
                              from_title=from_title, pdf=f"tailored/{cv['id']}.pdf" if pdf else None)
                if not from_title:
                    record["posting"] = posting[:20000]
                save_outreach(opp["key"], record)
                return self._json(HTTPStatus.OK, {"cv": {k: v for k, v in cv.items() if k != "posting"},
                                                  "posting": "" if from_title else posting, "from_title": from_title,
                                                  "pdf": bool(pdf), "tailored": ps.list_tailored(profile_dir)})

            if path == "/api/apply/login" and in_docker():
                raise ValueError("logging in opens a Chrome window - do it on your Mac (python3 tools/auto_apply.py "
                                 "--login); applying itself runs headless in Docker")

            if path == "/api/apply/start":
                keys = [str(k) for k in (body.get("keys") or [])][:200]
                if not keys:
                    raise ValueError("no jobs selected")
                answers = aa.load_answers(profile_dir)
                submit = bool(body["submit"]) if "submit" in body else answers.get("auto_submit", True) is not False
                items = []
                for key in keys:
                    opp = find_opportunity(key)
                    items.append((key, opp["url"], submit))
                added = apply_queue.add(items)
                return self._json(HTTPStatus.OK, {"added": added, "submit": submit, **apply_queue.status()})

            if path == "/api/apply/stop":
                apply_queue.stop()
                return self._json(HTTPStatus.OK, apply_queue.status())
            if path == "/api/apply/batch":
                return self._json(HTTPStatus.OK, {"batch": start_n_batch(int(body.get("count") or 0),
                                                                         str(body.get("order") or "newest"))})
            if path == "/api/apply/batch/stop":
                if n_batch["job"]:
                    n_batch["job"].stop()
                return self._json(HTTPStatus.OK, {"batch": n_batch["job"].status() if n_batch["job"] else None})

            if path == "/api/apply/login":
                if apply_queue.busy():
                    raise ValueError("wait until the current applications finish")
                subprocess.Popen([sys.executable, str(AUTO_APPLY), "--login", "--profile-dir", str(profile_dir)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return self._json(HTTPStatus.OK, {"ok": True})

            if path == "/api/apply/answers":
                raw = body.get("answers") or {}
                if not isinstance(raw, dict):
                    raise ValueError("answers must be an object")
                clean = {k: str(raw.get(k) or "").strip()[:600] for k in aa.ANSWER_KEYS}
                clean["consent"] = bool(raw.get("consent"))
                clean["auto_submit"] = bool(raw.get("auto_submit"))
                # Settings the panel does not show are kept as they were, never silently dropped.
                old = aa.load_answers(profile_dir)
                clean["tick_optional_boxes"] = bool(raw.get("tick_optional_boxes", old.get("tick_optional_boxes", False)))
                ps._atomic_write(profile_dir / "answers.json",
                                 json.dumps(clean, ensure_ascii=False, indent=2).encode("utf-8"))
                return self._json(HTTPStatus.OK, {"answers": clean})

            if path == "/api/batch/start":
                _, rows, _ = read_tracker(tracker)
                pairs = {(norm(r.get("company")), norm(r.get("role"))) for r in rows if norm(r.get("company"))}
                opps = with_match(read_opportunities(seen, pairs), profile_dir)
                min_match = int(body.get("min_match") or 0)
                opps = [o for o in opps if (o.get("match") or 0) >= min_match]
                started = batch_job.start(lambda progress: batch.prepare_all(
                    opps, profile_dir, progress, force=bool(body.get("force")),
                    polish_top=int(body.get("polish_top") or 0), drafts=bool(body.get("drafts", True))))
                return self._json(HTTPStatus.OK if started else HTTPStatus.CONFLICT,
                                  {"started": started, "jobs": len(opps), **batch_job.status()})

            if path == "/api/job/prepare":
                key = str(body.get("key") or "")
                opp = (with_match([find_opportunity(key)], profile_dir) or [None])[0]
                if body.get("rebuild"):
                    rec = load_outreach(key)
                    for k in ("cv_id", "pdf", "contacts", "draft"):
                        rec.pop(k, None)
                    save_outreach(key, rec)
                batch.prepare_all([opp], profile_dir, force=bool(body.get("rebuild")),
                                  polish_top=1 if body.get("polish") else 0, drafts=True)
                return self._json(HTTPStatus.OK, job_view(key))

            if path == "/api/settings/regions":
                chosen = [r for r in body.get("regions") or [] if r in job_finder.LOCATIONS] or ["paris"]
                f = profile_dir / "daily" / "regions.json"
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(json.dumps({"regions": chosen}), encoding="utf-8")
                return self._json(HTTPStatus.OK, {"regions": chosen})

            if path == "/api/settings/hunter":
                key = str(body.get("key") or "").strip()
                if not re.fullmatch(r"[A-Za-z0-9]{20,64}", key):
                    raise ValueError("that does not look like a Hunter API key")
                os.environ["HUNTER_API_KEY"] = key
                try:
                    q = hunter.quota()
                except hunter.HunterError as exc:
                    os.environ.pop("HUNTER_API_KEY", None)
                    raise ValueError(str(exc)) from exc
                hunter.save_key(key)
                return self._json(HTTPStatus.OK, {"ok": True, "quota": q})

            if path == "/api/outreach/find-person":
                key = str(body.get("key") or "")
                opp = find_opportunity(key)
                rec = load_outreach(key)
                if not rec.get("cv_id"):
                    raise ValueError("prepare this job first")
                notes = []
                # LinkedIn hiring team (one page read, only when not known yet)
                if "linkedin.com" in opp["url"] and "hiring_team" not in rec:
                    m = job_finder.LI_JOB.match(opp["url"])
                    try:
                        page = job_finder._get_text(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m.group(1)}",
                                                    job_finder.LINKEDIN_UA) if m else ""
                        rec["hiring_team"] = job_finder.linkedin_hiring_team(page)
                    except Exception as exc:
                        notes.append(f"LinkedIn page not readable now ({exc})")
                # Hunter, when connected
                pattern = (rec.get("hunter") or {}).get("pattern")
                if hunter.api_key():
                    try:
                        rec = hunter.enrich_record(rec, profile_dir / "cache")
                        pattern = rec["hunter"].get("pattern")
                    except hunter.HunterError as exc:
                        notes.append(f"Hunter: {exc}")
                else:
                    notes.append("Hunter not connected - add your key in Profile > Connections for verified recruiter emails")
                # probable addresses for named hiring-team members
                domain = hunter.domain_of(rec.get("site") or rec.get("company_url") or "")
                if not domain:
                    guess = outreach.company_site_from_name(rec.get("company") or "")
                    domain = hunter.domain_of(guess["url"]) if guess else None
                have = {c["email"] for c in rec.get("contacts") or []}
                for person in rec.get("hiring_team") or []:
                    for g in outreach.guess_emails(person["name"], domain, pattern):
                        if g["email"] not in have:
                            g["position"], g["linkedin"] = person.get("headline"), person.get("profile")
                            rec.setdefault("contacts", []).append(g)
                            have.add(g["email"])
                rec["find_person"] = {"on": date.today().isoformat(), "notes": notes}
                save_outreach(key, rec)
                return self._json(HTTPStatus.OK, job_view(key))

            if path == "/api/outreach/hunter":
                key = str(body.get("key") or "")
                find_opportunity(key)
                rec = load_outreach(key)
                if not rec.get("cv_id"):
                    raise ValueError("prepare this job first")
                try:
                    rec = hunter.enrich_record(rec, profile_dir / "cache")
                except hunter.HunterError as exc:
                    raise ValueError(str(exc)) from exc
                save_outreach(key, rec)
                view = job_view(key)
                try:
                    view["hunter_quota"] = hunter.quota()
                except hunter.HunterError:
                    view["hunter_quota"] = None
                return self._json(HTTPStatus.OK, view)

            if path == "/api/outreach/gmail-draft":
                key = str(body.get("key") or "")
                find_opportunity(key)
                try:
                    result = gmail_drafts.push(profile_dir, 1, keys=[key])
                except gmail_drafts.GmailError as exc:
                    raise ValueError(str(exc)) from exc
                if not result["pushed"]:
                    raise ValueError("nothing to put in Gmail - this job needs an address and a written email first")
                return self._json(HTTPStatus.OK, job_view(key))

            if path == "/api/outreach/save-draft":
                key = str(body.get("key") or "")
                find_opportunity(key)
                rec = load_outreach(key)
                if rec.get("gmail_draft"):  # edited after pushing: Gmail holds an older version
                    rec["gmail_draft"]["stale"] = True
                rec["draft"] = {**(rec.get("draft") or {}), "to": str(body.get("to") or "")[:200],
                                "subject": str(body.get("subject") or "")[:300], "body": str(body.get("body") or "")[:8000],
                                "edited": True}
                save_outreach(key, rec)
                return self._json(HTTPStatus.OK, {"ok": True})

            if path == "/api/outreach/contacts":
                opp = find_opportunity(str(body.get("key") or ""))
                details = job_finder.posting_details(opp["url"])
                found = outreach.find_contacts(opp, details)
                record = {**load_outreach(opp["key"]), **found, "key": opp["key"], "company": opp["company"],
                          "title": opp["title"], "posting": details["text"][:20000]}
                save_outreach(opp["key"], record)
                return self._json(HTTPStatus.OK, {k: v for k, v in record.items() if k != "posting"})

            if path == "/api/outreach/draft":
                profile = ps.load_profile(profile_dir)
                if not ps.has_content(profile):
                    raise ValueError("add your CV on the Profile tab first")
                opp = find_opportunity(str(body.get("key") or ""))
                record = load_outreach(opp["key"])
                posting = record.get("posting") or job_finder.fetch_posting(opp["url"])
                cv = None
                for item in ps.list_tailored(profile_dir):
                    if item.get("opportunity") == opp["key"]:
                        cv = ps.load_tailored(item["id"], profile_dir)
                        break
                draft = outreach.draft_email(profile, opp, posting, str(body.get("to") or ""), cv,
                                             use_claude=bool(body.get("claude", True)) and ps.claude_path() is not None)
                record.update(key=opp["key"], company=opp["company"], title=opp["title"], draft=draft,
                              posting=posting[:20000], cv_id=cv["id"] if cv else None)
                save_outreach(opp["key"], record)
                return self._json(HTTPStatus.OK, {"draft": draft, "cv_id": record["cv_id"]})

            if path == "/api/outreach/sent":
                opp = find_opportunity(str(body.get("key") or ""))
                to = clean_field(body.get("to"))
                record = load_outreach(opp["key"])
                cv_id = record.get("cv_id")
                with lock:
                    version = read_tracker(tracker)[2]
                    apply_edit(tracker, version, "add", {
                        "company": opp["company"], "role": opp["title"], "status": "applied", "channel": "cold email",
                        "source": opp["url"], "contact_person": to, "deadline": opp.get("deadline") or "",
                        "notes": f"cold email sent {date.today().isoformat()}" + (f" to {to}" if to else ""),
                        "cv_file": (f"profile/{record['pdf']}" if record.get("pdf") else f"profile/tailored/{cv_id}.json") if cv_id else "",
                    }, date.today())
                record["sent"] = {"to": to, "on": date.today().isoformat()}
                save_outreach(opp["key"], record)
                return self._json(HTTPStatus.OK, {"ok": True})

            if path == "/api/github/repos":
                user = github_import.username_from(str(body.get("user") or ""))
                try:
                    repos = github_import.fetch_repos(user, cache_dir=profile_dir / "cache")
                except github_import.GitHubError as exc:
                    raise ValueError(str(exc)) from exc
                github_cache[user.lower()] = repos
                mine = ps.load_profile(profile_dir)["projects"]
                return self._json(HTTPStatus.OK, {"user": user, "repos": [
                    {k: r.get(k) for k in ("repo", "name", "url", "description", "skills", "stars", "pushed", "has_content", "evidence")}
                    | {"excerpt": r["readme"][:280],
                       "in_profile": github_import.existing_project(github_import.repo_match_text(r), r["url"], mine) is not None}
                    for r in repos]})

            if path == "/api/github/import":
                user = github_import.username_from(str(body.get("user") or ""))
                repos = github_cache.get(user.lower())
                if repos is None:
                    raise ValueError("load the repositories first")
                wanted = set(body.get("repos") or [])
                chosen = [r for r in repos if r["repo"] in wanted]
                if not chosen:
                    raise ValueError("pick at least one repository")
                with profile_lock:
                    profile = ps.load_profile(profile_dir)
                    language = ps.detect_language(ps.profile_text(profile)) if ps.has_content(profile) else "French"
                    projects, warnings = github_import.to_projects(chosen, body.get("method") == "claude", language)
                    profile, counts = github_import.merge_into_profile(profile, projects, user)
                    ps.save_profile(profile, profile_dir)
                return self._json(HTTPStatus.OK, {**self._profile_payload(), "github": counts, "warnings": warnings})

            if path == "/api/cv/delete":
                cv_id = str(body.get("id") or "")
                if ps.load_tailored(cv_id, profile_dir) is None:
                    raise ValueError("no such CV")
                (profile_dir / "tailored" / f"{cv_id}.json").unlink()
                return self._json(HTTPStatus.OK, {"tailored": ps.list_tailored(profile_dir)})

            if path == "/api/search/start":
                profile = ps.load_profile(profile_dir)
                if not ps.has_content(profile):
                    raise ValueError("add your CV on the Profile tab first")
                location = str(body.get("location") or "paris")
                if location not in job_finder.LOCATIONS:
                    raise ValueError("unknown search area")
                started = search_job.start(lambda progress: job_finder.profile_search(
                    profile, seen, tracker, location, pages=3, progress=progress))
                return self._json(HTTPStatus.OK if started else HTTPStatus.CONFLICT,
                                  {"started": started, **search_job.status()})

            return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    return Handler


def serve(tracker: Path, seen: Path, port: int, open_browser: bool, profile_dir: Path = ps.PROFILE_DIR) -> None:
    token = secrets.token_urlsafe(24)
    port_ref = {"port": port}
    handler = make_handler(tracker, seen, token, port_ref, threading.Lock(), profile_dir)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    port_ref["port"] = server.server_address[1]
    url = f"http://127.0.0.1:{port_ref['port']}/"
    print(f"Application tracker running at {url}  (Ctrl+C to stop)")
    print(f"  tracker: {tracker}")
    print(f"  scraped jobs: {seen}")
    print(f"  profile: {profile_dir}")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--tracker", type=Path, default=TRACKER)
    p.add_argument("--seen", type=Path, default=STATE)
    p.add_argument("--profile-dir", type=Path, default=ps.PROFILE_DIR)
    p.add_argument("--no-browser", action="store_true")
    args = p.parse_args(argv)
    serve(args.tracker, args.seen, args.port, not args.no_browser, args.profile_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
