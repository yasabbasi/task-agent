"""Keep a file holding the maintainer App's installation token fresh; the key stays in memory."""

import argparse
import contextlib
import os
import signal
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import FrameType
from typing import Any

from task_agent.app_token import App, call, read_key
from task_agent.config import Config, load

OUT = Path(".worktrees/tokens/maintainer")
RETRY = 60


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--key-title", default="maintainer key")
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--every", type=int, default=45, choices=range(1, 60), metavar="1-59",
                        help="minutes between refreshes; a token lasts an hour")  # fmt: skip
    return parser.parse_args(argv)


def installation(app: App, cfg: Config) -> int:
    """The id of the App's installation on the owner's account, installed on every repo."""
    try:
        app_jwt = app.jwt()
    except Exception:
        raise SystemExit("the key could not sign a token. Fix: check --key-title") from None
    try:
        slug = call("GET", "/app", app_jwt)["slug"]
    except OSError as exc:
        fix = "Fix: check --client-id and that --key-title is that App's key"
        raise SystemExit(f"GitHub refused the App ({exc}). {fix}") from None
    install = f"install it at https://github.com/apps/{slug}/installations/new on"
    try:
        found: int = call("GET", f"/users/{cfg.owner}/installation", app_jwt)["id"]
    except OSError:
        raise SystemExit(
            f"{slug} is not installed on {cfg.owner}'s account. Fix: {install} it"
        ) from None
    missing = [repo for repo in cfg.repos if not on(repo, found, app_jwt)]
    if missing:
        names = ", ".join(missing)
        raise SystemExit(f"{slug} is not installed on {names}. Fix: {install} {names}")
    return found


def on(repo: str, found: int, app_jwt: str) -> bool:
    try:
        return bool(call("GET", f"/repos/{repo}/installation", app_jwt)["id"] == found)
    except OSError:
        return False


def mint(app: App, found: int, repos: list[str]) -> tuple[str, str]:
    """One token for these repos with every permission the installation has; and its expiry."""
    body = {"repositories": [repo.split("/")[1] for repo in repos]}
    answer = call("POST", f"/app/installations/{found}/access_tokens", app.jwt(), body)
    return answer["token"], answer["expires_at"]


def write(out: Path, token: str) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(out.name + ".part")
    part.unlink(missing_ok=True)
    with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write(token)
    os.replace(part, out)


def keep(
    app: App,
    found: int,
    repos: list[str],
    out: Path,
    every: int,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], Any] = print,
) -> None:
    """Refresh the token in out every `every` seconds until interrupted, then revoke it."""
    token, expires = "", 0.0
    try:
        while True:
            try:
                new, expires_at = mint(app, found, repos)
            except (OSError, KeyError, ValueError) as exc:
                log(f"refresh failed: {exc}; trying again in a minute")
                if token and clock() >= expires:
                    out.unlink(missing_ok=True)
                    token = ""
                    log(f"the token in {out} expired, so it was removed")
                sleep(RETRY)
                continue
            write(out, new)
            token, expires = new, datetime.fromisoformat(expires_at).timestamp()
            log(f"wrote a token to {out}; it expires at {expires_at}")
            sleep(every)
    finally:
        out.unlink(missing_ok=True)
        if token:
            revoke(token, out, log)


def revoke(token: str, out: Path, log: Callable[[str], Any]) -> None:
    try:
        call("DELETE", "/installation/token", token)
    except OSError as exc:
        log(f"removed {out}, but could not revoke the token: {exc}")
        return
    log(f"revoked the token and removed {out}")


def interrupt(number: int, frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    """Read the key once, then keep the token file fresh until Ctrl-C or SIGTERM."""
    args = parse(argv)
    cfg = load()
    app = App(args.client_id, read_key(args.key_title, cfg.key_vault))
    found = installation(app, cfg)
    signal.signal(signal.SIGTERM, interrupt)
    with contextlib.suppress(KeyboardInterrupt):
        keep(app, found, list(cfg.repos), cfg.root / args.out, args.every * 60, log=say)
    return 0


def say(line: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {line}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
