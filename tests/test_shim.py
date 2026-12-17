"""The instance shim (instance/dex): pin-aware dispatch, POSIX sh.

Run as a subprocess against a stub uvx on PATH — the shim's whole job is
choosing the ref and exec'ing, so the stub echoes the argv it got, and for
the launchd form runs the shim's own resolve with a stand-in release
environment's python.

Every case runs under each POSIX shell the machine has, because "POSIX sh"
is not one interpreter: macOS's /bin/sh is bash in POSIX mode and accepts
bashisms the shim must not rely on, while a Linux instance runs dash. A
shim bug that only bites under dash once shipped that way, so the suite
names the shells instead of trusting whatever /bin/sh happens to be.

The shim is copied to ``<instance>/bin/dex`` and run from a DIFFERENT
directory: the pin is read beside the shim, never from the working
directory, and a suite that ran it from the instance root would never
notice the difference.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dex_engine.sync import ENGINE_PYTHON

SHIM = Path(__file__).resolve().parent.parent / "instance" / "dex"

REPO = "git+https://github.com/leeovery/dex"
COMMIT = "8c40a95e0392c47b2e1c74ff1884c8d667c44e80"
LAUNCH = f"--python 3.14 --from {REPO}"

# `sh` is whatever the platform ships — bash on macOS, dash on Debian/Ubuntu —
# so bash, dash and ksh are also named outright: a machine that has them
# really exercises them, whatever its /bin/sh happens to be.
SHELLS = ("sh", "bash", "dash", "ksh")

# CI names the shells it guarantees here (space-separated) so a runner image
# that stops shipping one FAILS instead of quietly shrinking the matrix.
_REQUIRED = frozenset(os.environ.get("DEX_SHIM_SHELLS", "").split())

# What the stub uvx does when asked to run `python`, as the launchd form's
# resolve asks it: run the code it was given with the stand-in release
# environment's python, as uvx would with the real one's.
_RESOLVE = 'exec "{env}/python" "$@"'

# The stand-in environment's dex-serve: its pid, then each argument it got, one
# a line, so a space inside an argument cannot pass for two arguments.
_FAKE_DEX_SERVE = '#!/bin/sh\nprintf \'%s\\n\' "$$" "$@"\n'


def _uvx(resolve: str) -> str:
    """The stub uvx: each call said on stderr, and a launch's argv echoed.

    The echoed argv is the whole of what the shim decides for a launch, and a
    run that reaches it at all is a run that launched. A call whose command
    (its fifth argument, after --python and --from) is `python` is the
    launchd form's resolve, and does what ``resolve`` says with the rest.
    """
    return (
        '#!/bin/sh\necho "uvx $*" >&2\n'
        f'if [ "$5" = python ]; then\n  shift 5\n  {resolve}\nfi\n'
        'echo "$@"\n'
    )


@pytest.fixture(params=SHELLS)
def shell(request: pytest.FixtureRequest) -> str:
    name = request.param
    found = shutil.which(name)
    if found is None:
        if name in _REQUIRED:
            pytest.fail(f"DEX_SHIM_SHELLS requires {name!r}, but it is not on PATH")
        pytest.skip(f"{name} is not on PATH")
    return found


@pytest.fixture
def instance(tmp_path: Path) -> Path:
    """An instance root holding a copy of the shim at bin/dex."""
    root = tmp_path / "instance"
    (root / "bin").mkdir(parents=True)
    shutil.copy(SHIM, root / "bin" / "dex")
    return root


@pytest.fixture
def elsewhere(tmp_path: Path) -> Path:
    """The working directory every run uses: not the instance root."""
    cwd = tmp_path / "some-project"
    cwd.mkdir()
    return cwd


@pytest.fixture
def release_env(tmp_path: Path) -> Path:
    """A stand-in for uvx's environment of the release: the bin dir of one.

    Its python is this suite's own interpreter under the environment's path,
    so the resolve's code really runs and names wherever it was run from.
    """
    bin_dir = tmp_path / "release-env" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python").symlink_to(sys.executable)
    serve = bin_dir / "dex-serve"
    serve.write_text(_FAKE_DEX_SERVE)
    serve.chmod(0o755)
    return bin_dir


def write_uvx(bin_dir: Path, resolve: str) -> Path:
    bin_dir.mkdir(exist_ok=True)
    uvx = bin_dir / "uvx"
    uvx.write_text(_uvx(resolve))
    uvx.chmod(0o755)
    return bin_dir


@pytest.fixture
def fake_uvx(tmp_path: Path, release_env: Path) -> Path:
    return write_uvx(tmp_path / "fakebin", _RESOLVE.format(env=release_env))


def run_shim(
    shell: str, instance: Path, cwd: Path, fake_bin: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}")
    return subprocess.run(  # noqa: S603 — test-built args, no shell
        [shell, str(instance / "bin" / "dex"), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def run_as_one_process(
    shell: str, instance: Path, cwd: Path, fake_bin: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    """Run the shim as :func:`run_shim` does, its pid printed first on stdout.

    A wrapper says its pid, then execs the shell running the shim, so the
    shim runs in the process whose pid was said.
    """
    env = dict(os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}")
    wrapper = 'echo "$$"; exec "$@"'
    return subprocess.run(  # noqa: S603 — test-built args, no shell
        [shell, "-c", wrapper, "wrapper", shell, str(instance / "bin" / "dex"), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def uvx_calls(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [line for line in result.stderr.splitlines() if line.startswith("uvx ")]


def pin(instance: Path, line: str | bytes) -> None:
    path = instance / ".dex-engine-pin"
    if isinstance(line, bytes):
        path.write_bytes(line)
    else:
        path.write_text(line)


class TestRef:
    def test_no_pin_tracks_main(self, shell, instance, elsewhere, fake_uvx):
        result = run_shim(shell, instance, elsewhere, fake_uvx, "enrich", "run")
        assert result.returncode == 0
        assert result.stdout.strip() == f"{LAUNCH}@main dex-enrich run"

    def test_tag_only_pin_selects_the_tag(self, shell, instance, elsewhere, fake_uvx):
        pin(instance, "v0.2.0\n")
        result = run_shim(shell, instance, elsewhere, fake_uvx, "sync")
        assert result.stdout.strip() == f"{LAUNCH}@v0.2.0 dex-sync"

    def test_commit_is_what_the_launch_uses(self, shell, instance, elsewhere, fake_uvx):
        pin(instance, f"v0.2.0 {COMMIT}\n")
        result = run_shim(shell, instance, elsewhere, fake_uvx, "lint", "--write")
        assert result.stdout.strip() == f"{LAUNCH}@{COMMIT} dex-lint --write"


class TestPython:
    def test_the_launch_pins_python_3_14(self, shell, instance, elsewhere, fake_uvx):
        result = run_shim(shell, instance, elsewhere, fake_uvx, "sync")
        assert result.stdout.split()[:2] == ["--python", "3.14"]

    def test_the_shim_and_syncs_reexec_pin_the_same_python(
        self, shell, instance, elsewhere, fake_uvx
    ):
        result = run_shim(shell, instance, elsewhere, fake_uvx, "sync")
        assert result.stdout.split()[1] == ENGINE_PYTHON


ANCHOR = "/Users/someone/My Drive/dex-coffee"
LAUNCHD = ("serve", "--launchd", "--anchor", ANCHOR, "--instance", ANCHOR)


class TestLaunchdServe:
    """`serve --launchd` becomes the release's dex-serve, in the process launchd started.

    launchd answers a socket-activated job's check-in only from that process,
    and uvx would run the server as its child, so the shim asks uvx where the
    release's environment is and execs that environment's dex-serve itself.
    """

    def test_the_server_runs_in_the_process_that_ran_the_shim(
        self, shell, instance, elsewhere, fake_uvx
    ):
        result = run_as_one_process(shell, instance, elsewhere, fake_uvx, *LAUNCHD)
        assert result.returncode == 0
        shim_pid, serve_pid, *served = result.stdout.splitlines()
        assert serve_pid == shim_pid
        assert served == list(LAUNCHD[1:])

    def test_the_flag_anywhere_in_the_arguments_counts(self, shell, instance, elsewhere, fake_uvx):
        args = ("serve", "--instance", ANCHOR, "--anchor", ANCHOR, "--launchd")
        result = run_shim(shell, instance, elsewhere, fake_uvx, *args)
        assert result.stdout.splitlines()[1:] == list(args[1:])

    def test_the_environment_is_asked_of_uvx_for_the_pinned_release(
        self, shell, instance, elsewhere, fake_uvx
    ):
        pin(instance, f"v0.2.0 {COMMIT}\n")
        result = run_shim(shell, instance, elsewhere, fake_uvx, *LAUNCHD)
        (resolve,) = uvx_calls(result)
        assert resolve.startswith(f"uvx {LAUNCH}@{COMMIT} python -c ")
        assert resolve.split()[2] == ENGINE_PYTHON

    @pytest.mark.parametrize(
        "resolve",
        [
            pytest.param("exit 0", id="it-prints-nothing"),
            pytest.param("echo 'error: no such ref' >&2; exit 2", id="uvx-fails"),
            pytest.param('echo "$PWD"; exit 0', id="it-names-a-folder-with-no-dex-serve"),
        ],
    )
    def test_a_resolve_that_names_no_server_fails_without_spawning_one(
        self, shell, instance, elsewhere, tmp_path, resolve
    ):
        fake_bin = write_uvx(tmp_path / "fakebin", resolve)
        result = run_shim(shell, instance, elsewhere, fake_bin, *LAUNCHD)
        assert result.returncode == 1
        assert "serve --launchd cannot start" in result.stderr
        assert result.stdout == ""
        assert len(uvx_calls(result)) == 1

    def test_serve_without_the_flag_launches_through_uvx(
        self, shell, instance, elsewhere, fake_uvx
    ):
        result = run_shim(shell, instance, elsewhere, fake_uvx, "serve", "--instance", "/x")
        assert result.stdout.strip() == f"{LAUNCH}@main dex-serve --instance /x"
        assert len(uvx_calls(result)) == 1

    def test_the_flag_on_another_command_changes_nothing(
        self, shell, instance, elsewhere, fake_uvx
    ):
        result = run_shim(shell, instance, elsewhere, fake_uvx, "lint", "--launchd")
        assert result.stdout.strip() == f"{LAUNCH}@main dex-lint --launchd"


class TestWhereThePinIsRead:
    def test_pin_is_read_beside_the_shim_not_in_the_working_directory(
        self, shell, instance, elsewhere, fake_uvx
    ):
        pin(instance, "v0.2.0\n")
        (elsewhere / ".dex-engine-pin").write_text("v9.9.9\n")
        result = run_shim(shell, instance, elsewhere, fake_uvx, "lint")
        assert "@v0.2.0 dex-lint" in result.stdout

    def test_a_pin_in_the_working_directory_alone_is_ignored(
        self, shell, instance, elsewhere, fake_uvx
    ):
        (elsewhere / ".dex-engine-pin").write_text("v9.9.9\n")
        result = run_shim(shell, instance, elsewhere, fake_uvx, "lint")
        assert "@main dex-lint" in result.stdout

    def test_run_from_the_instance_root_still_works(self, shell, instance, fake_uvx):
        pin(instance, "v0.2.0\n")
        result = run_shim(shell, instance, instance, fake_uvx, "sync")
        assert "@v0.2.0 dex-sync" in result.stdout


class TestPinLine:
    @pytest.mark.parametrize(
        "field",
        [
            COMMIT[:39],  # too short
            COMMIT + "0",  # too long
            "8c40a95e0392c47b2e1c74ff1884c8d667c44eGG",  # not hex
            "main",
        ],
    )
    def test_a_second_field_that_is_not_a_commit_leaves_the_tag_in_charge(
        self, shell, instance, elsewhere, fake_uvx, field
    ):
        pin(instance, f"v0.2.0 {field}\n")
        result = run_shim(shell, instance, elsewhere, fake_uvx, "lint")
        assert result.stdout.strip() == f"{LAUNCH}@v0.2.0 dex-lint"

    def test_fields_after_the_commit_are_ignored(self, shell, instance, elsewhere, fake_uvx):
        pin(instance, f"v0.2.0 {COMMIT} whatever else\n")
        result = run_shim(shell, instance, elsewhere, fake_uvx, "lint")
        assert f"@{COMMIT} dex-lint" in result.stdout

    def test_pin_without_trailing_newline_still_reads(self, shell, instance, elsewhere, fake_uvx):
        pin(instance, f"v0.2.0 {COMMIT}")
        result = run_shim(shell, instance, elsewhere, fake_uvx, "lint")
        assert f"@{COMMIT} dex-lint" in result.stdout

    def test_crlf_pin_yields_a_clean_ref(self, shell, instance, elsewhere, fake_uvx):
        # A hand-edited pin saved with CRLF must not smuggle \r into the ref.
        pin(instance, f"v0.2.0 {COMMIT}\r\n".encode())
        result = run_shim(shell, instance, elsewhere, fake_uvx, "sync")
        assert f"@{COMMIT} dex-sync" in result.stdout
        assert "\r" not in result.stdout

    def test_crlf_tag_only_pin_yields_a_clean_ref(self, shell, instance, elsewhere, fake_uvx):
        pin(instance, b"v0.2.0\r\n")
        result = run_shim(shell, instance, elsewhere, fake_uvx, "sync")
        assert result.stdout.strip() == f"{LAUNCH}@v0.2.0 dex-sync"

    def test_surrounding_whitespace_is_stripped(self, shell, instance, elsewhere, fake_uvx):
        pin(instance, "  v0.2.0  \n")
        result = run_shim(shell, instance, elsewhere, fake_uvx, "lint")
        assert "@v0.2.0 dex-lint" in result.stdout

    def test_empty_pin_file_falls_back_to_main(self, shell, instance, elsewhere, fake_uvx):
        pin(instance, "\n")
        result = run_shim(shell, instance, elsewhere, fake_uvx, "enrich")
        assert "@main dex-enrich" in result.stdout


class TestUsage:
    def test_no_command_prints_usage_and_fails(self, shell, instance, elsewhere, fake_uvx):
        result = run_shim(shell, instance, elsewhere, fake_uvx)
        assert result.returncode == 1
        assert "usage: bin/dex" in result.stdout
