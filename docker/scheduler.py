"""The project's timed jobs inside Docker (the Mac uses launchd instead).

  daily search + preparation   08:30                              (tools/daily.py)
  recruiter-mail forwarding    08:00, 11:00, 14:00, 17:00, 20:00  (tools/recruiter_watch.py run)

Times are Europe/Paris (TZ in the image). A job that was due while the container was stopped is
not replayed; each job runs in its own process, one at a time, and a failure is logged, never fatal.
Override with SCHEDULE_DAILY="08:30" and SCHEDULE_MAIL="08:00,11:00,14:00,17:00,20:00" in .env.
"""
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

ROOT = "/workspace"
DAILY = [t.strip() for t in os.environ.get("SCHEDULE_DAILY", "08:30").split(",") if t.strip()]
MAIL = [t.strip() for t in os.environ.get("SCHEDULE_MAIL", "08:00,11:00,14:00,17:00,20:00").split(",") if t.strip()]
JOBS = [(t, "daily search", [sys.executable, "tools/daily.py"]) for t in DAILY] + \
       [(t, "recruiter mail", [sys.executable, "tools/recruiter_watch.py", "run"]) for t in MAIL]


def next_run(now: datetime, hhmm: str) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    at = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return at if at > now else at + timedelta(days=1)


def log(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def main() -> int:
    log("scheduler up: " + "; ".join(f"{name} at {t}" for t, name, _ in JOBS))
    while True:
        now = datetime.now()
        when, name, cmd = min(((next_run(now, t), n, c) for t, n, c in JOBS), key=lambda x: x[0])
        log(f"next: {name} at {when:%Y-%m-%d %H:%M}")
        time.sleep(max(1.0, (when - datetime.now()).total_seconds()))
        log(f"running {name}")
        try:
            done = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=6 * 3600)
            tail = (done.stdout + done.stderr).strip().splitlines()[-6:]
            log(f"{name} finished (exit {done.returncode})" + ("".join(f"\n    {line}" for line in tail)))
        except Exception as exc:  # noqa: BLE001 - logged, the scheduler keeps going
            log(f"{name} failed: {exc}")
        time.sleep(61)  # never run the same minute twice


if __name__ == "__main__":
    sys.exit(main())
