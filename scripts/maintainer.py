"""Push a hand-written branch and open its pull request as the maintainer App, on request."""

import argparse
import contextlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
import urllib.error
from pathlib import Path

from task_agent.app_token import Api, App, call, read_key
from task_agent.config import ROOT, Config, load
from task_agent.dispatch import SECRET_RE, git

INBOX = ROOT / ".worktrees" / "requests" / "maintainer"
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
KEYS = {"repo", "branch", "title", "body"}
MAX_BYTES = 100_000
BRANCH_RE = re.compile(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*")
KEY_FILE = "TASK_AGENT_KEY_FILE, not --key-title, names the key"
HELD: list[Api] = []


class Refused(Exception):
    pass


def read(path: Path) -> dict[str, str]:
    """The request in a file, or Refused when it is not a small regular file of four strings."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Refused("the request is not a regular file") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Refused("the request is not a regular file")
    with os.fdopen(fd, "rb") as file:
        raw = file.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise Refused(f"the request is over {MAX_BYTES} bytes")
    try:
        request = json.loads(raw)
    except ValueError:
        raise Refused("the request is not valid JSON") from None
    if not isinstance(request, dict) or set(request) != KEYS:
        raise Refused(f"the request must hold exactly the keys {', '.join(sorted(KEYS))}")
    if not all(isinstance(value, str) for value in request.values()):
        raise Refused("every value in the request must be a string")
    return request


def check(path: Path, cfg: Config) -> dict[str, str]:
    """The request, or Refused with the reason; nothing here calls GitHub."""
    request = read(path)
    repo, branch, title = request["repo"], request["branch"], request["title"]
    if repo not in cfg.repos:
        raise Refused(f"{repo} is not under [tool.task-agent.repos]")
    if branch == "main" or branch.startswith("agent/") or not BRANCH_RE.fullmatch(branch):
        raise Refused(f"{branch!r} is not <type>/<short-name>, or is main or an agent branch")
    if not title.strip() or len(title) > 72 or title.splitlines() != [title]:
        raise Refused("the title must be one line of 1 to 72 characters")
    try:
        git(cfg.target(repo).clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    except OSError, subprocess.SubprocessError:
        raise Refused(f"the clone of {repo} has no branch {branch}") from None
    return request


def reason(exc: Exception) -> str:
    """One line on what went wrong, with GitHub's own message when it sent one."""
    if isinstance(exc, urllib.error.HTTPError):
        try:
            reply = json.loads(exc.read())
            words = [reply.get("message", "")]
            words += [e.get("message", "") for e in reply.get("errors", []) if isinstance(e, dict)]
        except ValueError, OSError, AttributeError, TypeError:
            words = []
        text = f"HTTP {exc.code}" + (": " + "; ".join(w for w in words if w) if any(words) else "")
    elif isinstance(exc, subprocess.CalledProcessError):
        text = f"git: {(exc.stderr or '').strip() or exc.returncode}"
    elif isinstance(exc, (KeyError, IndexError, TypeError, ValueError)):
        text = f"a reply GitHub sent was not as expected: {exc}"
    else:
        text = f"{type(exc).__name__}: {exc}"
    for api in HELD:
        text = text.replace(api.token, "[token]")
    return SECRET_RE.sub("[token]", " ".join(text.split()))


def revoke(api: Api) -> None:
    with contextlib.suppress(Exception):
        call("DELETE", "/installation/token", api.token)
    HELD.remove(api)


def publish(app: App, cfg: Config, request: dict[str, str]) -> str:
    """Push the branch and open its pull request, or find the open one; return its URL."""
    repo, branch = request["repo"], request["branch"]
    clone = cfg.target(repo).clone
    changed = git(clone, "diff", "--name-only", f"origin/main...refs/heads/{branch}", "--")
    workflows = any(name.startswith(".github/workflows/") for name in changed.splitlines())
    scope = {"contents": "write", "pull_requests": "write"} | (
        {"workflows": "write"} if workflows else {}
    )
    api = app.token(repo, **scope)
    HELD.append(api)
    try:
        url, ref = f"https://github.com/{repo}.git", f"refs/heads/{branch}"
        git(clone, "push", "--quiet", url, f"{ref}:{ref}", token=api.token)
        owner = repo.split("/")[0]
        if found := api("GET", f"/pulls?head={owner}:{branch}&state=open"):
            return str(found[0]["html_url"])
        body = {"title": request["title"], "body": request["body"], "head": branch, "base": "main"}
        return str(api("POST", "/pulls", body)["html_url"])
    except Exception as exc:
        return f"failed: {reason(exc)}"
    finally:
        revoke(api)


def serve(app: App, cfg: Config, path: Path) -> str:
    """The result line for one request."""
    try:
        request = check(path, cfg)
    except Refused as exc:
        return f"refused: {exc}"
    try:
        return publish(app, cfg, request)
    except Exception as exc:
        return f"failed: {reason(exc)}"


def sweep(app: App, cfg: Config, inbox: Path) -> None:
    """Answer every request in the inbox, then remove it."""
    for path in sorted(inbox.glob("*.json")):
        line = serve(app, cfg, path)
        path.with_suffix(".result").write_text(line + "\n")
        with contextlib.suppress(OSError):
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            else:
                path.unlink()
        print(f"{path.name}: {line}", flush=True)


def loop(app: App, cfg: Config, inbox: Path) -> None:
    while True:
        sweep(app, cfg, inbox)
        time.sleep(1)


def key_fix(title: str, vault: str) -> str:
    if os.environ.get("TASK_AGENT_KEY_FILE"):
        return KEY_FILE + ": point it at the maintainer App's private key, or unset it"
    return (
        f"store the maintainer App's private key in 1Password's vault {vault!r} as {title!r},"
        " or pass its title as --key-title"
    )


def start(app: App, cfg: Config) -> str | None:
    """Why the App can't serve the configured repos, with the fix, or None when it can."""
    try:
        token = app.jwt()
        slug = call("GET", "/app", token)["slug"]
        missing = []
        for repo in cfg.repos:
            try:
                call("GET", f"/repos/{repo}/installation", token)
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                missing.append(repo)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            fix = "pass the maintainer App's client id as --client-id"
            fix += f"; {KEY_FILE}" if os.environ.get("TASK_AGENT_KEY_FILE") else ""
            return f"GitHub refused this client id with this key. Fix: {fix}"
        return f"GitHub could not be reached: {reason(exc)}"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"GitHub could not be reached: {reason(exc)}"
    if missing:
        url = f"https://github.com/apps/{slug}/installations/new"
        return f"the App is not installed on {', '.join(missing)}. Fix: install it at {url}"
    return None


def main(argv: list[str] | None = None) -> int:
    """Serve requests until Ctrl-C, SIGTERM or SIGHUP."""
    for name in SIGNALS:
        signal.signal(name, signal.default_int_handler)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--key-title", default="maintainer key")
    args = parser.parse_args(argv)
    try:
        cfg = load()
        try:
            app = App(args.client_id, read_key(args.key_title, cfg.key_vault))
            app.jwt()
        except (SystemExit, Exception) as exc:
            why = str(exc.code).splitlines()[0] if isinstance(exc, SystemExit) else ""
            why = why or f"the key can't sign a token ({type(exc).__name__})"
            print(f"{why}\nFix: {key_fix(args.key_title, cfg.key_vault)}", file=sys.stderr)
            return 1
        if problem := start(app, cfg):
            print(problem, file=sys.stderr)
            return 1
        INBOX.mkdir(parents=True, exist_ok=True)
        print(f"maintainer: serving requests in {INBOX}; Ctrl-C stops it", flush=True)
        loop(app, cfg, INBOX)
    except KeyboardInterrupt:
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
        try:
            for api in list(HELD):
                revoke(api)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        print("maintainer: stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
