#!/usr/bin/env python3
"""Apply to N jobs: the newest (or best-matching) offers not tried yet, until N reach the employer.

  python3 tools/apply_batch.py 10            (apply until 10 are sent - one offer at a time)
  python3 tools/apply_batch.py 10 --list     (only show which offers would be tried, in order)

Offers come from the tracker's prepared jobs (profile/outreach/*.json), best match first. Skipped up
front, before any AI call: offers already tried (profile/auto_apply/log.jsonl), already sent, contract
types the candidate does not want (answers.json contract_wanted), and sites that cannot work yet
(LinkedIn and Free-Work need a login; Welcome to the Jungle and APEC block automated browsers).
Each offer runs tools/auto_apply.py --submit --headless (10-minute cap each). "Sent" counts the
statuses submitted and submitted_unconfirmed; up to 3 x N offers are tried, since some have closed.
The tracker app's "Apply to N jobs" button runs the same thing.
"""

from __future__ import annotations

import argparse
import json
import time
import signal
import re
import os
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import auto_apply as aa  # noqa: E402
import profile_store as ps  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SENT = {"submitted", "submitted_unconfirmed"}
# Not automatable today: login needed (LinkedIn, Free-Work, France Travail) or bot walls (WTTJ, APEC).
SKIP_HOSTS = ("linkedin.com", "free-work.com", "francetravail.fr", "welcometothejungle.com", "apec.fr")


# A run that failed because the AI itself was unavailable (Claude not logged in, Groq down...) says
# nothing about the offer: it is tried again by the next batch.
AI_DOWN = re.compile(r"AI unavailable|Claude unavailable|not logged in|duration_api_ms|claude failed|"
                     r"Groq unreachable|all Groq models", re.I)


def ai_failure(entry: dict) -> bool:
    text = f"{entry.get('why') or ''} {' '.join(entry.get('left') or [])}"
    return entry.get("status") in {"needs_you", "error", "no_form"} and bool(AI_DOWN.search(text))


def tried(profile_dir: Path) -> set[str]:
    """Keys and URLs of every offer auto-apply already ran on - dry runs, and runs that only failed because
    the AI was unavailable, excluded (those offers are tried again). A later real outcome always counts."""
    last: dict[str, dict] = {}
    try:
        lines = (profile_dir / "auto_apply" / "log.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    for line in lines:
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(e, dict) and e.get("status") != "dry_run":
            for x in (e.get("key"), e.get("url")):
                if x:
                    last[x] = e
    return {x for x, e in last.items() if not ai_failure(e)}


SEEN = ROOT / "job_scraper" / "seen_jobs.json"
FIT_SCORE = {"high": 80, "medium": 50}  # scraped offers not prepared yet; "low" fit is never tried
CLOSED = {"applied", "rejected", "dismissed", "expired", "archived"}


def _seen(path: Path) -> dict[str, dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    jobs = data.get("seen", data) if isinstance(data, dict) else {}
    return jobs if isinstance(jobs, dict) else {}


def candidates(profile_dir: Path = ps.PROFILE_DIR, order: str = "newest", seen_path: Path | None = None) -> list[dict]:
    """Offers to try. order='newest': most recently posted first (match breaks ties); 'match': best match
    first. Prepared jobs (profile/outreach) and found-but-not-prepared ones (job_scraper/seen_jobs.json,
    high/medium fit only - auto_apply builds their CV itself) both count."""
    done = tried(profile_dir)
    answers = aa.load_answers(profile_dir)
    wanted = str(answers.get("contract_wanted") or "")
    max_years = answers.get("max_experience_years")
    seen = _seen(seen_path or profile_dir.parent / "job_scraper" / "seen_jobs.json")  # next to this profile
    pool: dict[str, dict] = {}
    for path in (profile_dir / "outreach").glob("*.json"):
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        key = r.get("key") or path.stem
        s = seen.get(key, {})
        pool[key] = {"key": key, "url": str(r.get("url") or ""), "company": r.get("company", ""),
                     "title": r.get("title", ""), "match": r.get("match") or 0, "portal": r.get("portal", ""),
                     "date": s.get("posted_date") or s.get("first_seen") or "", "posting": r.get("posting") or "",
                     "sent": bool(r.get("sent"))}
    for key, s in seen.items():
        if key in pool or s.get("fit") not in FIT_SCORE or s.get("status") in CLOSED:
            continue
        pool[key] = {"key": key, "url": str(s.get("url") or ""), "company": s.get("company", ""),
                     "title": s.get("title", ""), "match": FIT_SCORE[s["fit"]], "portal": s.get("portal", ""),
                     "date": s.get("posted_date") or s.get("first_seen") or "", "posting": "", "sent": False}
    rows = []
    for r in pool.values():
        url = r["url"]
        host = (urlsplit(url).hostname or "").lower()
        if not url or r["sent"] or r["key"] in done or url in done:
            continue
        if any(host == h or host.endswith("." + h) for h in SKIP_HOSTS):
            continue
        if aa.unwanted_contract(str(r["title"] or ""), r["posting"], wanted):
            continue
        if aa.too_senior(str(r["title"] or ""), r["posting"], max_years):
            continue
        rows.append({k: r[k] for k in ("key", "url", "company", "title", "match", "portal", "date")})
    if order == "match":
        rows.sort(key=lambda r: (r["match"] or 0, r["date"] or ""), reverse=True)
    else:
        rows.sort(key=lambda r: (r["date"] or "", r["match"] or 0), reverse=True)
    return rows


STEP_LINE = re.compile(r"^\s*(✓|✗|!|\[ai step|asking Claude|reading the code|code received|Handed over|Form page|"
                       r"Posting language|Applying with|WAITING)", re.I)


def _kill(proc: subprocess.Popen) -> None:
    """Stop the run and the browser it started (its own process group)."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
    except (ProcessLookupError, subprocess.TimeoutExpired, OSError):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass


def run_one(url: str, submit: bool = True, timeout: int = 660, on_line=None, cancel=None, cmd=None) -> dict:
    """One headless auto_apply run (its own 10-minute cap; `timeout` is only a safety net).
    on_line(text) gets each progress line as it happens; cancel() -> True stops the run at once."""
    cmd = cmd or [sys.executable, "-u", str(ROOT / "tools" / "auto_apply.py"), url,
                  "--submit" if submit else "--no-submit", "--headless"]
    proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            stdin=subprocess.DEVNULL, start_new_session=True, bufsize=1)
    lines: list[str] = []

    def read():
        for line in proc.stdout:
            lines.append(line.rstrip("\n"))
            if on_line and STEP_LINE.search(line):
                on_line(line.strip()[:160])
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    deadline = time.time() + timeout
    while proc.poll() is None:
        if cancel and cancel():
            _kill(proc)
            reader.join(timeout=5)
            return {"status": "cancelled", "why": "stopped by you - nothing was submitted after the stop"}
        if time.time() > deadline:
            _kill(proc)
            reader.join(timeout=5)
            return {"status": "error", "why": "gave up after 11 minutes"}
        time.sleep(0.5)
    reader.join(timeout=10)
    for line in reversed(lines):
        if line.startswith("RESULT "):
            try:
                return json.loads(line[7:])
            except json.JSONDecodeError:
                break
    return {"status": "error", "why": "\n".join(lines[-6:])[-300:] or "auto_apply failed"}


class Batch:
    """Apply until `target` are sent. State is readable while it runs (the tracker polls it)."""

    def __init__(self, target: int, profile_dir: Path = ps.PROFILE_DIR, runner=None, max_factor: int = 3,
                 order: str = "newest"):
        """runner(job) -> auto_apply's RESULT dict; default: run_one(job['url']) with live steps and Stop."""
        self.target, self.profile_dir, self.order = max(1, int(target)), profile_dir, order
        self.runner = runner or (lambda job: run_one(job["url"], on_line=self.on_line, cancel=self.cancelled))
        self.step = ""
        self.max_tries = self.target * max_factor
        self.sent, self.results, self.current, self.running, self.stopped = 0, [], None, False, False
        self.lock = threading.Lock()

    def status(self) -> dict:
        with self.lock:
            return {"target": self.target, "sent": self.sent, "tried": len(self.results), "running": self.running,
                    "current": self.current, "step": self.step, "stopped": self.stopped,
                    "results": list(self.results[-50:])}

    def stop(self) -> None:
        """Stops the run at once: the job in progress is killed (run_one polls cancelled())."""
        with self.lock:
            self.stopped = True

    def cancelled(self) -> bool:
        with self.lock:
            return self.stopped

    def on_line(self, text: str) -> None:
        with self.lock:
            self.step = text

    def run(self, log=print) -> dict:
        with self.lock:
            self.running = True
        try:
            for job in candidates(self.profile_dir, self.order):
                with self.lock:
                    if self.stopped or self.sent >= self.target or len(self.results) >= self.max_tries:
                        break
                    self.current = {k: job[k] for k in ("company", "title", "url")}
                    self.step = "opening the offer"
                log(f"[{len(self.results) + 1}] {job['company']} - {job['title'][:60]}")
                res = self.runner(job)
                row = {**self.current, "status": res.get("status", "error"), "why": res.get("why", ""),
                       "secs": res.get("secs")}
                with self.lock:
                    self.results.append(row)
                    if row["status"] in SENT:
                        self.sent += 1
                log(f"    -> {row['status']}{(' - ' + row['why'][:100]) if row['why'] else ''}  ({self.sent}/{self.target} sent)")
        finally:
            with self.lock:
                self.running, self.current, self.step = False, None, ""
        return self.status()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("count", type=int, help="how many applications to send")
    p.add_argument("--list", action="store_true", help="only list the offers that would be tried")
    p.add_argument("--order", choices=["newest", "match"], default="newest",
                   help="newest posted first (default) or best match first")
    args = p.parse_args(argv)
    pool = candidates(order=args.order)
    if not args.list:
        ok, why = ps.claude_ready()
        if not ok:
            sys.exit(why)
    if args.list:
        for i, r in enumerate(pool[: args.count * 3], 1):
            print(f"{i:3}. {r['date'] or '?':<10} {r['match']:>3} | {r['company']} - {r['title'][:55]} | {r['url']}")
        print(f"{len(pool)} offers can be tried")
        return 0
    out = Batch(args.count, order=args.order).run()
    print(f"DONE: {out['sent']} sent out of {out['tried']} tried")
    return 0


if __name__ == "__main__":
    sys.exit(main())
