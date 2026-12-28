"""Command line: run the MCP server (the default) or log in for the web API."""

from __future__ import annotations

import argparse
import sys

from . import web
from ._app import YandexIotError


def _login(png: str | None, timeout: float) -> None:
    import segno

    login = web.start_qr_login()
    code = segno.make_qr(login.link)
    if png:
        code.save(png, kind="png", scale=10, border=4)
        print(f"The QR code is in {png}")
    else:
        code.terminal(compact=True)
    print(
        "Scan the code with the phone camera or the Yandex app and confirm, "
        f"or open this link on a device that is logged in:\n  {login.link}\n"
        "Waiting for the confirmation..."
    )
    account = web.wait_qr_login(login, timeout)
    path = web.save_account(account)
    print(f"Logged in as {account['login']}; saved to {path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="yandex-iot-mcp", description=__doc__)
    commands = parser.add_subparsers(dest="command")
    login = commands.add_parser(
        "login",
        help="log in to a Yandex account by QR code",
        description="Log in to a Yandex account by QR code. The stored "
        "token gives access to the whole account: keep the file private.",
    )
    login.add_argument("--png", help="save the QR code to this PNG file")
    login.add_argument(
        "--timeout", type=float, default=600, help="seconds to wait (600)"
    )
    commands.add_parser("status", help="show which account is logged in")
    args = parser.parse_args(argv)
    try:
        if args.command == "login":
            _login(args.png, args.timeout)
            return 0
        if args.command == "status":
            account = web.load_account()
            if account is None:
                print("not logged in")
                return 1
            print(f"logged in as {account.get('login')}")
            return 0
    except (YandexIotError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130

    from .server import main as serve

    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
