#!/usr/bin/env python3
"""Manage LemmeTube user accounts from the command line.

Uses the same database as the server (``DATABASE_URL`` / ``DOWNLOAD_DIR``) and
may run while the server is up. Passwords are read interactively (or from
stdin with ``--password-stdin``) and only their scrypt hashes are stored.

    python src/manage_users.py list
    python src/manage_users.py add alice
    python src/manage_users.py passwd alice
    python src/manage_users.py delete alice
    echo 's3cret-pass' | python src/manage_users.py add bob --password-stdin

In Docker:  docker compose exec lemmetube python src/manage_users.py add alice
"""

from __future__ import annotations

import argparse
import getpass
import sys

from core.config import Settings
from core.passwords import PasswordPolicyError, hash_password, validate_password
from services.auth import validate_username
from services.job_repository import DatabaseError
from services.user_repository import UserExistsError, UserRepository


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("Password: ")
        if getpass.getpass("Repeat password: ") != password:
            raise PasswordPolicyError("The passwords do not match")
    validate_password(password)
    return password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage LemmeTube user accounts.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list accounts")
    for name, help_text in (("add", "create an account"), ("passwd", "set a new password (logs the user out)")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("username")
        p.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    p = sub.add_parser("delete", help="delete an account and its sessions")
    p.add_argument("username")
    args = parser.parse_args(argv)

    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    try:
        with UserRepository(settings.db_path, admin_username=settings.admin_username) as repo:
            if args.command == "list":
                users = repo.list_users()
                if not users:
                    print("No accounts.")
                for user in users:
                    last = user.last_login_at.isoformat(timespec="seconds") if user.last_login_at else "never"
                    print(f"{user.username}\tcreated {user.created_at.isoformat(timespec='seconds')}\t"
                          f"last login {last}")
                return 0

            username = validate_username(args.username)
            if args.command == "add":
                if repo.get_user(username):
                    print(f"User {username!r} already exists.", file=sys.stderr)
                    return 1
                repo.create_user(username, hash_password(_read_password(args.password_stdin)))
                print(f"Created user {username!r}.")
            elif args.command == "passwd":
                user = repo.get_user(username)
                if user is None:
                    print(f"No user {username!r}.", file=sys.stderr)
                    return 1
                repo.set_password(user.id, hash_password(_read_password(args.password_stdin)))
                print(f"Password updated for {username!r}; existing sessions were signed out.")
            elif args.command == "delete":
                if not repo.delete_user(username):
                    print(f"No user {username!r}.", file=sys.stderr)
                    return 1
                print(f"Deleted user {username!r}.")
    except (PasswordPolicyError, UserExistsError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except DatabaseError as exc:
        print(f"{exc} ({settings.db_path})", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nAborted.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
