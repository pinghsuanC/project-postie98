import argparse
import sys

import requests

from app.auth.device_auth_client import DeviceAuthClient
from app.desktop_client import DesktopClient
from exceptions import ApiError

DIVIDER = "=" * 75


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="postie98", description="Send files phone -> PC."
    )
    parser.add_argument(
        "--unregister",
        action="store_true",
        help="revoke this device on the server and delete its local identity",
    )
    return parser.parse_args(argv)


def unregister() -> bool:
    answer = input("Type 'unregister' to revoke this device: ")
    if answer.strip() != "unregister":
        print("Cancelled.")
        return False
    return DeviceAuthClient().unregister()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.unregister:
            return 0 if unregister() else 1
        DesktopClient().execute()
        return 0
    except (requests.ConnectionError, requests.Timeout) as e:
        print(f"Server not reachable. Aborted. ({e.__class__.__name__})")
    except requests.HTTPError as e:
        # only raised where you call raise_for_status()
        print(f"Server error {e.__class__.__name__}")
    except ApiError as e:
        print(f"Server refused: {e}")
    print(f"{DIVIDER}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
