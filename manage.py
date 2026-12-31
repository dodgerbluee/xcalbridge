"""Tasks for whoever runs the server.

In the container: docker exec -it xcalbridge python manage.py reset-password USERNAME
"""

from __future__ import annotations

import argparse
import getpass
import sys

from database import init_db
from services import accounts


def main() -> int:
    parser = argparse.ArgumentParser(prog="manage.py")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list-users", help="show who can sign in")
    reset = commands.add_parser("reset-password", help="set a new password and let the person in again")
    reset.add_argument("username")
    options = parser.parse_args()

    init_db()
    if options.command == "list-users":
        for user in accounts.list_users():
            notes = [text for on, text in [(user.is_admin, "instance admin"), (user.disabled, "disabled")] if on]
            print(user.username, f"({', '.join(notes)})" if notes else "")
        return 0
    if sys.stdin.isatty():
        password = getpass.getpass("New password: ")
        if password != getpass.getpass("Again: "):
            print("The two passwords don't match.", file=sys.stderr)
            return 1
    else:
        password = sys.stdin.readline().rstrip("\n")
    try:
        accounts.reset_password(options.username, password)
    except accounts.AccountError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"{options.username} can sign in with the new password.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
