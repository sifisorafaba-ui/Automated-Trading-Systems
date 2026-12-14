"""Manage dashboard users. Passwords are typed at a hidden prompt, never on the command line.

    python -m app.auth.users add sifiso --role operator
    python -m app.auth.users add viewer1 --role viewer
    python -m app.auth.users password sifiso
    python -m app.auth.users disable viewer1
    python -m app.auth.users list
"""

import argparse
import getpass
import sys

from sqlalchemy import select

from app.auth.security import MIN_PASSWORD, hash_password
from app.domain import AuditCategory, Severity
from app.models import User
from app.services.reporting import audit


def _ask() -> str:
    pw = getpass.getpass(f"Password (min {MIN_PASSWORD} characters): ")
    if pw != getpass.getpass("Repeat password: "):
        raise SystemExit("Passwords do not match.")
    return pw


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Manage dashboard users")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("username")
    a.add_argument("--role", choices=["viewer", "operator"], required=True)
    sub.add_parser("password").add_argument("username")
    sub.add_parser("disable").add_argument("username")
    sub.add_parser("list")
    args = p.parse_args(argv)

    from app.db.session import SessionLocal

    with SessionLocal() as db:
        if args.cmd == "list":
            for u in db.scalars(select(User).order_by(User.username)):
                print(f"{u.username:20} {u.role:9} {'active' if u.is_active else 'disabled'}")
            return 0
        user = db.scalar(select(User).where(User.username == args.username))
        if args.cmd == "add":
            if user:
                print(f"{args.username} already exists")
                return 2
            try:
                db.add(User(username=args.username, password_hash=hash_password(_ask()),
                            role=args.role))
            except ValueError as exc:
                print(exc)
                return 2
            msg = f"user {args.username} added ({args.role})"
        elif user is None:
            print(f"no user {args.username}")
            return 2
        elif args.cmd == "password":
            try:
                user.password_hash = hash_password(_ask())
            except ValueError as exc:
                print(exc)
                return 2
            msg = f"password changed for {args.username}"
        else:
            user.is_active = False
            msg = f"user {args.username} disabled"
        audit(db, AuditCategory.CONTROL, "cli", "user_" + args.cmd, msg, Severity.WARNING,
              actor="cli")
        db.commit()
        print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
