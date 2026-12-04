#!/usr/bin/env python3
"""On the Mac: give the Docker containers the secrets that live in the macOS Keychain.

  python3 tools/docker_env.py           write .env and secrets/site_passwords.json (both gitignored, mode 600)
  python3 tools/docker_env.py --check   only show which secrets were found

Linux containers have no Keychain. This copies, from the Keychain: the Groq key, the LangSmith key,
the job mailbox's app password, the Hunter key and the per-site account passwords auto-apply created.
docker compose passes .env to the containers at run time (never into the image: .dockerignore
excludes it) and mounts secrets/ at /secrets. Values already in .env that the Keychain does not hold
(ANTHROPIC_API_KEY, SCHEDULE_*...) are kept. Run it again after adding a key on the Mac.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / ".env"
SECRETS = ROOT / "secrets"


def keychain(service: str, account: str) -> str | None:
    r = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def read_env(path: Path) -> dict[str, str]:
    out = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def collect() -> tuple[dict[str, str], dict[str, str]]:
    env = {}
    try:
        mailbox = json.loads((ROOT / "profile" / "mailbox.json").read_text(encoding="utf-8")).get("address", "")
    except (OSError, json.JSONDecodeError):
        mailbox = ""
    for var, service, account in (("GROQ_API_KEY", "ai-job-search-groq", "groq"),
                                  ("LANGSMITH_API_KEY", "ai-job-search-langsmith", "langsmith"),
                                  ("JOB_MAILBOX_PASSWORD", "ai-job-search-mailbox", mailbox),
                                  ("HUNTER_API_KEY", "ai-job-search-hunter", "hunter")):
        if account and (value := keychain(service, account)):
            env[var] = value
    sites = {}
    try:
        accounts = json.loads((ROOT / "profile" / "site_accounts.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        accounts = {}
    for site in accounts:
        if (pwd := keychain("ai-job-search-sites", site)):
            sites[site] = pwd
    return env, sites


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--check", action="store_true", help="only list what was found")
    a = p.parse_args(argv)
    if sys.platform != "darwin":
        sys.exit("Run this on the Mac (it reads the macOS Keychain).")
    env, sites = collect()
    print("Keychain:", ", ".join(env) or "nothing", f"| site accounts: {', '.join(sites) or 'none'}")
    if a.check:
        return 0
    merged = {**read_env(ENV), **env, "UID": str(os.getuid()), "GID": str(os.getgid())}
    lines = ["# Written by tools/docker_env.py for docker compose - gitignored, never commit it.",
             "# ANTHROPIC_API_KEY=...   (optional: else log in once with `docker compose run --rm app claude`)"]
    lines += [f"{k}={v}" for k, v in merged.items()]
    fd = os.open(ENV, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(ENV, 0o600)
    SECRETS.mkdir(mode=0o700, exist_ok=True)
    target = SECRETS / "site_passwords.json"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(sites, fh, indent=2)
    print(f"Wrote {ENV.name} ({len(merged)} values) and secrets/site_passwords.json ({len(sites)} sites), mode 600.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
