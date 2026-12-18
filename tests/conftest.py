"""Shared fixtures for the engine test suite.

``instance`` builds the corpus/state/enrichment/cache skeleton in a tmp
dir, and ``no_directives_pending`` records every shipped directive in it;
``own_git`` runs git in tmp repositories, kept apart from the
machine's config; ``FakeDriver`` is the scriptable driver the pipeline tests drive;
``FlippableProvider`` is the availability seam the waiting-cohort tests
toggle.
"""

import datetime
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from hypothesis import HealthCheck, settings

if "MUTANT_UNDER_TEST" in os.environ:
    # A mutmut run collects its test-to-function map and then re-runs the
    # covering tests to prove the tree is clean — both inside one process, so
    # every `@given` property is called from two executors and hypothesis fails
    # it as a correctness health check. Here it is an artifact of the harness,
    # not of the test: the same property passes alone. Only mutmut sets this
    # variable, so the ordinary suite keeps the check.
    settings.register_profile("mutmut", suppress_health_check=[HealthCheck.differing_executors])
    settings.load_profile("mutmut")

from dex_engine.directives import record_shipped
from dex_engine.pipeline.types import (
    Availability,
    Content,
    Format,
    Instance,
    Kind,
    Need,
    Outcome,
    WorkUnit,
)
from dex_engine.pipeline.urls import base_canonical

# Every variable gh reads a token from, so none can sign a test in.
_GH_TOKENS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


@pytest.fixture(scope="session")
def _gh_signed_out(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("gh-signed-out")


@pytest.fixture(autouse=True)
def _no_real_github(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, _gh_signed_out: Path
) -> None:
    """Every test but a live check runs with ``gh`` signed out and no token in reach.

    The engine files its own failures as public issues through ``gh``, and a
    path a test never meant to reach, a mutant or a fake left out, otherwise
    files them for real: a mutation run filed three. An empty config folder
    holds no account, so ``gh`` refuses before it reaches GitHub.
    """
    if request.node.get_closest_marker("live"):
        return
    monkeypatch.setenv("GH_CONFIG_DIR", str(_gh_signed_out))
    for name in _GH_TOKENS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def own_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """A git runner for repositories under ``tmp_path``, with nothing of the machine's.

    The maintainer's own config and any repository around the tmp tree are
    kept out, so what a test sees is what it built.
    """
    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    config = tmp_path / "gitconfig"
    config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    def git(root: Path, *args: str) -> None:
        subprocess.run(  # noqa: S603 — test-built args, no shell
            ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t.test", *args],  # noqa: S607 — PATH resolution is the dependency contract
            check=True,
            capture_output=True,
        )

    return git


@pytest.fixture
def instance(tmp_path: Path) -> Instance:
    """A skeleton instance: the corpus/state/enrichment/cache tree in a tmp dir."""
    inst = Instance(root=tmp_path)
    for directory in (inst.corpus_dir, inst.state_dir, inst.enrichment_dir, inst.cache_dir):
        directory.mkdir()
    return inst


@pytest.fixture
def no_directives_pending(instance: Instance) -> Instance:
    """The skeleton instance with every shipped directive recorded, as ``dex-new`` leaves one.

    The content commands refuse while a directive is pending, so a test that
    drives one through its ``main`` starts from here.
    """
    record_shipped(instance.root, engine="0.0.0", date=datetime.date(2026, 1, 1))
    return instance


def _default_fetch(_unit: WorkUnit) -> Content:
    return Content(meta={"title": "t"}, body="substantial body " * 30)


class FakeDriver:
    """A scriptable driver: the fetch behavior is injected per test.

    ``fetch_fn`` may return an outcome or raise; every handed unit is
    recorded on ``fetched`` so tests can assert what the run dispatched.
    """

    def __init__(
        self,
        kind: Kind = Kind.WEB,
        *,
        fetch_fn: Callable[[WorkUnit], Outcome] | None = None,
        sleep: float = 0.0,
    ) -> None:
        self.kind = kind
        self.sleep = sleep
        self._fetch_fn = fetch_fn or _default_fetch
        self.fetched: list[WorkUnit] = []

    def matches(self, url: str) -> bool:  # noqa: ARG002 — fakes are catch-alls
        return True

    def canonical(self, url: str) -> str:
        return base_canonical(url)

    def fetch(self, unit: WorkUnit) -> Outcome:
        self.fetched.append(unit)
        return self._fetch_fn(unit)


class FlippableProvider:
    """An availability seam the waiting-cohort tests flip on and off."""

    def __init__(self) -> None:
        self.ok = False
        self.reason = "not installed"

    def __call__(
        self,
        need: Need,  # noqa: ARG002 — one switch for every need
        fmt: Format | None = None,  # noqa: ARG002 — and every format
    ) -> Availability:
        return Availability(ok=self.ok, reason=self.reason)


@pytest.fixture
def fake_driver() -> type[FakeDriver]:
    """The FakeDriver factory."""
    return FakeDriver


@pytest.fixture
def flippable_provider() -> FlippableProvider:
    """A fresh FlippableProvider, starting unavailable."""
    return FlippableProvider()
