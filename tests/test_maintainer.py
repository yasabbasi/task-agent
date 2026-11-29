import importlib.util
import io
import json
import os
import signal
import urllib.error
from collections.abc import Callable, Iterator
from email.message import Message
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from conftest import ROOT, FakeApi, FakeApp, run_git

from task_agent import config

URL = "https://example/pull/1"


@pytest.fixture
def maintainer() -> Iterator[ModuleType]:
    spec = importlib.util.spec_from_file_location("maintainer", ROOT / "scripts" / "maintainer.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    handlers = {name: signal.getsignal(name) for name in module.SIGNALS}
    yield module
    for name, handler in handlers.items():
        signal.signal(name, handler)


@pytest.fixture
def revoked(maintainer: ModuleType, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Each revoked token, and whether any result file existed when it was revoked."""
    seen: list[tuple[str, bool]] = []

    def call(method: str, path: str, token: str, body: Any = None) -> Any:
        assert (method, path) == ("DELETE", "/installation/token")
        seen.append((token, any(Path(os.environ["INBOX"]).glob("*.result"))))

    monkeypatch.setattr(maintainer, "call", call)
    return seen


@pytest.fixture
def inbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "inbox"
    folder.mkdir()
    monkeypatch.setenv("INBOX", str(folder))
    return folder


def branch(cfg: config.Config, name: str, path: str = "notes.md") -> None:
    run_git(cfg.clone, "checkout", "--quiet", "-b", name, "origin/main")
    (cfg.clone / path).parent.mkdir(parents=True, exist_ok=True)
    (cfg.clone / path).write_text("hand-written\n")
    run_git(cfg.clone, "add", "-A")
    run_git(cfg.clone, "commit", "--quiet", "-m", "hand-written")
    run_git(cfg.clone, "checkout", "--quiet", "main")


def ask(inbox: Path, name: str = "r", **changes: Any) -> Path:
    request = {"repo": "owner/repo", "branch": "feat/notes", "title": "Add notes", "body": "Hi"}
    path = inbox / f"{name}.json"
    path.write_text(json.dumps(request | changes))
    return path


def answer(inbox: Path, name: str = "r") -> str:
    assert not (inbox / f"{name}.json").exists()
    return (inbox / f"{name}.result").read_text()


def app_with(api: FakeApi) -> FakeApp:
    api.token = "token-1"
    return FakeApp(api)


def test_a_request_pushes_the_branch_and_opens_a_pull_request(
    maintainer: ModuleType, cfg: config.Config, github: Path, inbox: Path, revoked: list[Any]
) -> None:
    branch(cfg, "feat/notes")
    app = app_with(FakeApi())
    ask(inbox)
    maintainer.sweep(app, cfg, inbox)
    assert answer(inbox) == URL + "\n"
    assert app.asked == [("owner/repo", {"contents": "write", "pull_requests": "write"})]
    head = run_git(cfg.clone, "rev-parse", "feat/notes")
    assert run_git(github, "rev-parse", "feat/notes") == head
    body = {"title": "Add notes", "body": "Hi", "head": "feat/notes", "base": "main"}
    assert app.api.posted("/pulls") == [body]
    assert revoked == [("token-1", False)]


def test_a_workflow_change_asks_for_workflows_write(
    maintainer: ModuleType, cfg: config.Config, inbox: Path, revoked: list[Any]
) -> None:
    branch(cfg, "ci/gate", ".github/workflows/gate.yml")
    app = app_with(FakeApi())
    ask(inbox, branch="ci/gate")
    maintainer.sweep(app, cfg, inbox)
    assert answer(inbox) == URL + "\n"
    assert app.asked[0][1] == {"contents": "write", "pull_requests": "write", "workflows": "write"}


def test_an_open_pull_request_is_only_pushed(
    maintainer: ModuleType, cfg: config.Config, inbox: Path, revoked: list[Any]
) -> None:
    branch(cfg, "feat/notes")
    app = app_with(FakeApi({"/pulls?head=owner:feat/notes": [{"html_url": "https://example/7"}]}))
    ask(inbox)
    maintainer.sweep(app, cfg, inbox)
    assert answer(inbox) == "https://example/7\n"
    assert app.api.posted("/pulls") == []


BAD: dict[str, Callable[[Path], object]] = {
    "a directory": lambda inbox: (inbox / "r.json").mkdir(),
    "a symlink": lambda inbox: (inbox / "r.json").symlink_to(ask(inbox, "o").rename(inbox / "o")),
    "too big": lambda inbox: ask(inbox, body="x" * 100_000),
    "not JSON": lambda inbox: (inbox / "r.json").write_text("{"),
    "not an object": lambda inbox: (inbox / "r.json").write_text("[]"),
    "another key": lambda inbox: ask(inbox, draft=True),
    "a missing key": lambda inbox: (inbox / "r.json").write_text('{"repo": "owner/repo"}'),
    "a value not a string": lambda inbox: ask(inbox, body=1),
    "an unknown repo": lambda inbox: ask(inbox, repo="owner/other"),
    "main": lambda inbox: ask(inbox, branch="main"),
    "an agent branch": lambda inbox: ask(inbox, branch="agent/issue-1"),
    "uppercase": lambda inbox: ask(inbox, branch="feat/Notes"),
    "no type": lambda inbox: ask(inbox, branch="notes"),
    "an underscore": lambda inbox: ask(inbox, branch="feat/my_notes"),
    "a branch the clone lacks": lambda inbox: ask(inbox, branch="feat/other"),
    "an empty title": lambda inbox: ask(inbox, title=" "),
    "a long title": lambda inbox: ask(inbox, title="x" * 73),
    "two lines": lambda inbox: ask(inbox, title="Add\nnotes"),
}


@pytest.mark.parametrize("make", BAD.values(), ids=BAD.keys())
def test_a_bad_request_is_refused_before_any_call(
    maintainer: ModuleType,
    cfg: config.Config,
    inbox: Path,
    revoked: list[Any],
    make: Callable[[Path], object],
) -> None:
    branch(cfg, "feat/notes")
    app = app_with(FakeApi())
    make(inbox)
    maintainer.sweep(app, cfg, inbox)
    assert answer(inbox).startswith("refused: ")
    assert answer(inbox).count("\n") == 1
    assert app.asked == [] and app.api.calls == [] and revoked == []


def http_error(code: int, reply: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api", code, "Bad", Message(), io.BytesIO(reply))


def test_a_failure_is_a_failed_line_after_revoking_and_serving_goes_on(
    maintainer: ModuleType, cfg: config.Config, inbox: Path, revoked: list[Any]
) -> None:
    branch(cfg, "feat/notes")
    reply = b'{"message": "Validation Failed", "errors": [{"message": "No commits"}]}'
    errors = iter([http_error(422, reply), urllib.error.URLError("timed out"), KeyError("x")])

    class Failing(FakeApi):
        def __call__(self, method: str, path: str, body: Any = None) -> Any:
            raise next(errors)

    app = app_with(Failing())
    for name in ("a", "b", "c"):
        ask(inbox, name)
    maintainer.sweep(app, cfg, inbox)
    assert answer(inbox, "a") == "failed: HTTP 422: Validation Failed; No commits\n"
    assert answer(inbox, "b") == "failed: URLError: <urlopen error timed out>\n"
    assert answer(inbox, "c") == "failed: a reply GitHub sent was not as expected: 'x'\n"
    assert revoked == [("token-1", False), ("token-1", True), ("token-1", True)]
    assert sorted(p.name for p in inbox.iterdir()) == ["a.result", "b.result", "c.result"]


def test_a_git_failure_is_a_failed_line_without_the_token(
    maintainer: ModuleType,
    cfg: config.Config,
    github: Path,
    inbox: Path,
    revoked: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    branch(cfg, "feat/notes")
    run_git(cfg.clone, "commit", "--quiet", "--allow-empty", "-m", "ahead")
    run_git(cfg.clone, "push", "--quiet", "origin", "main:refs/heads/feat/notes")
    app = app_with(FakeApi())
    ask(inbox)
    maintainer.sweep(app, cfg, inbox)
    line = answer(inbox)
    assert line.startswith("failed: git: ") and "rejected" in line
    assert "token-1" not in line + capsys.readouterr().out
    assert revoked == [("token-1", False)] and maintainer.HELD == []


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_a_signal_revokes_the_held_token_and_exits_with_one_line(
    maintainer: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    inbox: Path,
    revoked: list[Any],
    name: str,
) -> None:
    def read_key(title: str, vault: str) -> str:
        assert title == "maintainer key"
        assert all(signal.getsignal(s) is signal.default_int_handler for s in maintainer.SIGNALS)
        return "key"

    def loop(app: Any, cfg: Any, folder: Path) -> None:
        maintainer.HELD.append(FakeApi())
        os.kill(os.getpid(), getattr(signal, name))

    monkeypatch.setattr(maintainer, "read_key", read_key)
    monkeypatch.setattr(maintainer.App, "jwt", lambda self: "jwt")
    monkeypatch.setattr(maintainer, "start", lambda app, cfg: None)
    monkeypatch.setattr(maintainer, "loop", loop)
    monkeypatch.setattr(maintainer, "INBOX", inbox)
    assert maintainer.main(["--client-id", "Iv1"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "maintainer: stopped"
    assert revoked == [("t", False)] and maintainer.HELD == []


@pytest.mark.parametrize("key_file", [False, True])
def test_an_unreadable_key_stops_with_a_fix(
    maintainer: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    key_file: bool,
) -> None:
    def read_key(title: str, vault: str) -> str:
        raise SystemExit("could not read the key\nFix: run `make doctor`")

    monkeypatch.setattr(maintainer, "read_key", read_key)
    if key_file:
        monkeypatch.setenv("TASK_AGENT_KEY_FILE", "/nowhere")
    else:
        monkeypatch.delenv("TASK_AGENT_KEY_FILE", raising=False)
    assert maintainer.main(["--client-id", "Iv1", "--key-title", "m"]) == 1
    err = capsys.readouterr().err
    assert "could not read the key" in err and "make doctor" not in err
    assert ("TASK_AGENT_KEY_FILE, not --key-title, names the key" in err) is key_file
    assert ("'m'" in err) is not key_file


def test_a_key_that_cannot_sign_stops_with_a_fix(
    maintainer: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(maintainer, "read_key", lambda title, vault: "not a key")
    monkeypatch.delenv("TASK_AGENT_KEY_FILE", raising=False)
    assert maintainer.main(["--client-id", "Iv1"]) == 1
    err = capsys.readouterr().err
    assert "can't sign" in err and "'maintainer key'" in err and "not a key" not in err


def start_with(maintainer: ModuleType, monkeypatch: pytest.MonkeyPatch, **errors: Exception) -> Any:
    def call(method: str, path: str, token: str, body: Any = None) -> Any:
        for prefix, error in errors.items():
            if path.startswith(prefix.replace("_", "/")):
                raise error
        return {"slug": "yasabbasi-maintainer"}

    monkeypatch.setattr(maintainer, "call", call)
    monkeypatch.setattr(FakeApp, "jwt", lambda self: "jwt")
    cfg = config.Config("owner/repo", "a", "x", "k", "v", repos={"owner/repo": ".", "o/b": "b"})
    return maintainer.start(FakeApp(), cfg)


def test_start_accepts_an_app_installed_everywhere(
    maintainer: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert start_with(maintainer, monkeypatch) is None


def test_start_names_a_wrong_client_id(
    maintainer: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TASK_AGENT_KEY_FILE", "/key")
    problem = start_with(maintainer, monkeypatch, _app=http_error(401, b"{}"))
    assert "--client-id" in problem and "TASK_AGENT_KEY_FILE" in problem


def test_start_names_each_repo_without_the_app(
    maintainer: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem = start_with(maintainer, monkeypatch, _repos_o_b=http_error(404, b"{}"))
    assert "o/b" in problem and "owner/repo" not in problem
    assert "https://github.com/apps/yasabbasi-maintainer/installations/new" in problem


@pytest.mark.parametrize(
    "error", [http_error(500, b'{"message": "Server Error"}'), urllib.error.URLError("offline")]
)
def test_start_says_github_could_not_be_reached(
    maintainer: ModuleType, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    problem = start_with(maintainer, monkeypatch, _repos_o_b=error)
    assert problem.startswith("GitHub could not be reached: ")
    assert "Server Error" in problem or "offline" in problem
