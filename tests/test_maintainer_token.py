import importlib.util
import urllib.error
from dataclasses import replace
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from conftest import CFG, ROOT

from task_agent import config
from task_agent.app_token import App

KEY = "plainword"


@pytest.fixture
def mt() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mt", ROOT / "scripts" / "maintainer_token.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cfg(tmp_path: Path) -> config.Config:
    repos = {"owner/repo": ".", "owner/other": "../other"}
    return replace(CFG, root=tmp_path, clone=tmp_path, repos=repos)


class Clock:
    """Time that moves only when the code sleeps; the last sleep allowed stops the loop."""

    def __init__(self, sleeps: int) -> None:
        self.now, self.slept, self.sleeps = 1_800_000_000.0, list[float](), sleeps

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        if len(self.slept) == self.sleeps:
            raise KeyboardInterrupt
        self.slept.append(seconds)
        self.now += seconds


class GitHub:
    """Answers the App's calls; paths in `fail` answer with that HTTP status."""

    def __init__(self, clock: Clock, **fail: int) -> None:
        self.clock, self.fail, self.minted = clock, fail, 0
        self.calls: list[tuple[str, str, str, Any]] = []

    def __call__(self, method: str, path: str, token: str, body: Any = None) -> Any:
        self.calls.append((method, path, token, body))
        for name, code in self.fail.items():
            if name in path:
                raise urllib.error.HTTPError(path, code, "Nope", Message(), None)
        if path == "/app":
            return {"slug": "maintainer-test"}
        if path.endswith("/installation"):
            return {"id": 7}
        if path.endswith("/access_tokens"):
            self.minted += 1
            expires = datetime.fromtimestamp(self.clock.now + 3600, UTC).isoformat()
            return {"token": f"token-{self.minted}", "expires_at": expires}
        return None


class FakeApp(App):
    def jwt(self) -> str:
        return "jwt-1"


def keep(mt: ModuleType, out: Path, clock: Clock, lines: list[str]) -> None:
    with pytest.raises(KeyboardInterrupt):
        mt.keep(FakeApp("id", KEY), 7, ["owner/repo", "owner/other"], out, 45 * 60,
                clock=clock.time, sleep=clock.sleep, log=lines.append)  # fmt: skip


def test_arguments_have_the_documented_defaults(mt: ModuleType) -> None:
    args = mt.parse(["--client-id", "abc"])
    assert (args.client_id, args.key_title, args.every) == ("abc", "maintainer key", 45)
    assert args.out == Path(".worktrees/tokens/maintainer")
    with pytest.raises(SystemExit):
        mt.parse([])


def test_main_reads_the_key_once_from_the_configured_vault(
    mt: ModuleType, cfg: config.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[tuple[str, str]] = []
    kept: list[tuple[Any, ...]] = []
    handlers: list[Any] = []
    monkeypatch.setattr(mt, "load", lambda: cfg)

    def read_key(title: str, vault: str) -> str:
        read.append((title, vault))
        return KEY

    monkeypatch.setattr(mt, "read_key", read_key)
    monkeypatch.setattr(mt, "installation", lambda app, cfg: 7)
    monkeypatch.setattr(mt.signal, "signal", lambda number, handler: handlers.append(handler))
    monkeypatch.setattr(mt, "keep", lambda *args, **kw: kept.append(args))
    assert mt.main(["--client-id", "abc", "--every", "30"]) == 0
    assert read == [("maintainer key", "v")]
    assert kept[0][1:] == (7, ["owner/repo", "owner/other"], cfg.root / mt.OUT, 1800)
    assert handlers == [mt.interrupt]
    with pytest.raises(KeyboardInterrupt):
        mt.interrupt(15, None)


def test_the_installation_is_found_on_the_owners_account(
    mt: ModuleType, cfg: config.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = GitHub(Clock(0))
    monkeypatch.setattr(mt, "call", github)
    assert mt.installation(FakeApp("id", KEY), cfg) == 7
    assert ("GET", "/users/owner/installation", "jwt-1", None) in github.calls


def test_one_token_is_asked_for_the_configured_repos_and_no_permission_by_name(
    mt: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = Clock(0)
    github = GitHub(clock)
    monkeypatch.setattr(mt, "call", github)
    keep(mt, tmp_path / "token", clock, [])
    posts = [call for call in github.calls if call[0] == "POST"]
    assert posts == [
        ("POST", "/app/installations/7/access_tokens", "jwt-1", {"repositories": ["repo", "other"]})
    ]


def test_the_token_is_written_with_mode_600_in_one_step_and_never_printed(
    mt: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock, lines, seen = Clock(1), list[str](), list[Any]()
    monkeypatch.setattr(mt, "call", GitHub(clock))
    replace_file = mt.os.replace
    out = tmp_path / "tokens" / "maintainer"

    def replaced(src: Path, dst: Path) -> None:
        seen.append((Path(src).stat().st_mode & 0o777, Path(src).read_text(), dst))
        replace_file(src, dst)
        seen.append(out.read_text())

    monkeypatch.setattr(mt.os, "replace", replaced)
    keep(mt, out, clock, lines)
    assert seen[:2] == [(0o600, "token-1", out), "token-1"]
    assert lines[0] == f"wrote a token to {out}; it expires at 2027-01-15T09:00:00+00:00"
    assert not [line for line in lines if "token-" in line or "jwt-1" in line or KEY in line]


def test_the_token_is_refreshed_every_period_until_stopped(
    mt: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = Clock(2)
    github = GitHub(clock)
    monkeypatch.setattr(mt, "call", github)
    lines: list[str] = []
    keep(mt, tmp_path / "token", clock, lines)
    assert clock.slept == [2700, 2700] and github.minted == 3
    assert [line.startswith("wrote a token") for line in lines] == [True, True, True, False]


def test_a_failed_refresh_retries_each_minute_and_removes_the_token_once_expired(
    mt: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock, lines, out = Clock(20), list[str](), tmp_path / "token"
    github = GitHub(clock)
    monkeypatch.setattr(mt, "call", github)
    mint = mt.mint

    def flaky(*args: Any) -> Any:
        github.fail = {"access_tokens": 500} if github.minted else {}
        return mint(*args)

    monkeypatch.setattr(mt, "mint", flaky)
    keep(mt, out, clock, lines)
    assert clock.slept == [2700] + [60] * 19
    assert "refresh failed: HTTP Error 500: Nope; trying again in a minute" in lines
    assert lines.index(f"the token in {out} expired, so it was removed") == 17
    assert not out.exists()
    assert not [call for call in github.calls if call[0] == "DELETE"]


def test_stopping_revokes_the_token_and_removes_the_file(
    mt: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock, lines, out = Clock(0), list[str](), tmp_path / "token"
    github = GitHub(clock)
    monkeypatch.setattr(mt, "call", github)
    keep(mt, out, clock, lines)
    assert github.calls[-1] == ("DELETE", "/installation/token", "token-1", None)
    assert not out.exists() and lines[-1] == f"revoked the token and removed {out}"


def test_a_key_that_cannot_be_read_stops_with_the_fix(
    mt: ModuleType, cfg: config.Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(mt, "load", lambda: cfg)
    monkeypatch.setenv("TASK_AGENT_KEY_FILE", str(tmp_path / "missing"))
    with pytest.raises(SystemExit, match="could not read the key file"):
        mt.main(["--client-id", "abc"])
    with pytest.raises(SystemExit, match="Fix: check --key-title") as stop:
        mt.installation(App("abc", KEY), cfg)
    assert KEY not in str(stop.value)


def test_a_wrong_client_id_stops_with_the_fix(
    mt: ModuleType, cfg: config.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mt, "call", GitHub(Clock(0), app=401))
    with pytest.raises(SystemExit, match="HTTP Error 401.*Fix: check --client-id") as stop:
        mt.installation(FakeApp("id", KEY), cfg)
    assert "jwt-1" not in str(stop.value)


def test_an_app_missing_from_a_repo_stops_with_the_fix(
    mt: ModuleType, cfg: config.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mt, "call", GitHub(Clock(0), **{"owner/other": 404}))
    fix = "install it at https://github.com/apps/maintainer-test/installations/new on owner/other"
    with pytest.raises(SystemExit, match=f"not installed on owner/other. Fix: {fix}$"):
        mt.installation(FakeApp("id", KEY), cfg)
    monkeypatch.setattr(mt, "call", GitHub(Clock(0), users=404))
    with pytest.raises(SystemExit, match="not installed on owner's account"):
        mt.installation(FakeApp("id", KEY), cfg)
