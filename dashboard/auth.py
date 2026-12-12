"""
Dashboard sign-in (plan step 9, roadmap #7): bearer tokens with a role.

    python -m dashboard.auth add NAME viewer|operator --file FILE   # prints a new token once
    python -m dashboard.auth list --file FILE
    .venv/bin/python dashboard/server.py --host 0.0.0.0 --auth FILE

The file keeps each token's SHA-256, never the token. Roles:
  viewer    reads runs (every GET under /api/)
  operator  also launches and stops runs, approves or rejects, pins, pauses, sets safe mode (every POST)

Without --auth, a server on a loopback address treats every caller as the local operator (the demo laptop,
as before), and a server on any other address is read-only: its POSTs are refused.

Role in the harness: the people side of governance on the dashboard. dashboard/server.py builds one Auth at
start and asks who() on every /api/ request; the user and role it returns are what agent/governance.py writes
into the operator log and the audit chain with each approval or override.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import secrets
import sys
from pathlib import Path

import yaml

ROLES = ("viewer", "operator")


def _sha(token: str) -> str:
    """The SHA-256 hex of a token: what the token file keeps instead of the token."""
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    """Who a request is: (user, role), or None."""

    def __init__(self, path: str | Path | None, host: str = "127.0.0.1"):
        """Load the token file (None: no sign-in) and check every user's role and hash; note whether the
        server listens on a loopback address, which decides who an unsigned caller is.
        """
        self.path = Path(path) if path else None
        self.users: list[dict] = []
        if self.path is not None:
            self.users = list((yaml.safe_load(self.path.read_text()) or {}).get("users") or [])
            bad = [u.get("name") for u in self.users if u.get("role") not in ROLES or len(str(u.get("sha256", ""))) != 64]
            if bad:
                raise ValueError(f"{self.path}: users with a bad role or hash: {bad}")
        try:
            self.loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            self.loopback = host in ("localhost",)

    @property
    def mode(self) -> str:
        """How callers are identified: tokens, local (loopback without a file: every caller is the operator)
        or read-only (no file on another address).
        """
        return "tokens" if self.path is not None else ("local" if self.loopback else "read-only")

    def who(self, header: str | None) -> tuple[str, str] | None:
        """(user, role) for a request's Authorization header, or None when a token is needed and missing or
        unknown. Hashes are compared in constant time.
        """
        if self.path is None:
            return ("local", "operator") if self.loopback else ("anonymous", "viewer")
        token = (header or "").removeprefix("Bearer ").strip()
        if not token:
            return None
        digest = _sha(token)
        for u in self.users:
            if hmac.compare_digest(digest, str(u["sha256"])):
                return str(u["name"]), str(u["role"])
        return None


def add(path: str | Path, name: str, role: str) -> str:
    """Add a user; returns the new token (shown once)."""
    if role not in ROLES:
        raise ValueError(f"role {role!r}: one of {ROLES}")
    p = Path(path)
    data = (yaml.safe_load(p.read_text()) or {}) if p.exists() else {}
    users = [u for u in data.get("users") or [] if u.get("name") != name]
    token = secrets.token_urlsafe(24)
    users.append({"name": name, "role": role, "sha256": _sha(token)})
    p.write_text(yaml.safe_dump({"users": users}, sort_keys=False))
    p.chmod(0o600)
    return token


def main(argv: list[str] | None = None) -> int:
    """CLI: add a user (prints the new token once) or list the users and roles of a token file."""
    ap = argparse.ArgumentParser(prog="python -m dashboard.auth")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("name")
    a.add_argument("role", choices=ROLES)
    a.add_argument("--file", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--file", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "add":
        print(add(args.file, args.name, args.role))
        return 0
    for u in (yaml.safe_load(Path(args.file).read_text()) or {}).get("users") or []:
        print(f"{u['name']:20s} {u['role']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
