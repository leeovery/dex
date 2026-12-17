"""Tests for serve/cli.py: argument shape and the refusals that never start a server."""

from pathlib import Path

import pytest

from dex_engine.serve.cli import build_parser, main

from .conftest import BOOKS, COFFEE


class TestParser:
    def test_at_least_one_instance_is_required(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args([])

    def test_the_flag_repeats(self, roots):
        args = build_parser().parse_args(["--instance", str(roots[0]), "--instance", str(roots[1])])
        assert args.instances == [Path(roots[0]), Path(roots[1])]

    def test_typoed_flags_are_loud(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["--instances", "."])

    def test_stdio_is_the_default(self, roots):
        args = build_parser().parse_args(["--instance", str(roots[0])])
        assert not args.launchd
        assert args.anchor is None

    def test_the_launchd_mode_takes_an_anchor(self, roots):
        args = build_parser().parse_args(
            ["--launchd", "--anchor", str(roots[0]), "--instance", str(roots[0])]
        )
        assert args.launchd
        assert args.anchor == Path(roots[0])


class TestMain:
    def test_a_missing_root_exits_cleanly(self, tmp_path):
        with pytest.raises(SystemExit) as excinfo:
            main(["--instance", str(tmp_path / "absent")])
        assert "dex-serve" in str(excinfo.value)
        assert "no such directory" in str(excinfo.value)

    def test_a_root_that_is_not_an_instance_exits_cleanly(self, tmp_path):
        with pytest.raises(SystemExit) as excinfo:
            main(["--instance", str(tmp_path)])
        assert "not a dex instance" in str(excinfo.value)

    def test_a_duplicate_name_exits_before_serving(self, roots, tmp_path):
        clone = tmp_path / "elsewhere" / COFFEE
        (clone / "corpus").mkdir(parents=True)
        (clone / "state").mkdir()
        with pytest.raises(SystemExit) as excinfo:
            main(["--instance", str(roots[0]), "--instance", str(clone)])
        assert COFFEE in str(excinfo.value)

    def test_launchd_without_an_anchor_is_refused(self, roots, capsys):
        with pytest.raises(SystemExit) as excinfo:
            main(["--instance", str(roots[0]), "--launchd"])
        assert excinfo.value.code == 2
        assert "--launchd needs --anchor" in capsys.readouterr().err

    def test_an_anchor_without_launchd_is_refused(self, roots, capsys):
        with pytest.raises(SystemExit) as excinfo:
            main(["--instance", str(roots[0]), "--anchor", str(roots[0])])
        assert excinfo.value.code == 2
        assert "--anchor applies only with --launchd" in capsys.readouterr().err

    def test_an_anchor_that_is_not_an_instance_exits_before_serving(self, roots, tmp_path):
        with pytest.raises(SystemExit) as excinfo:
            main(["--instance", str(roots[0]), "--launchd", "--anchor", str(tmp_path)])
        assert "dex-serve" in str(excinfo.value)
        assert "not a dex instance" in str(excinfo.value)

    def test_a_valid_roster_reaches_the_transport(self, roots, monkeypatch):
        # The one thing left to check: main hands the built server to stdio.
        served = {}
        monkeypatch.setattr(
            "dex_engine.serve.cli.build_server",
            lambda roster: type(
                "Stub",
                (),
                {"run": lambda _self, transport: served.update(roster=roster, transport=transport)},
            )(),
        )
        main(["--instance", str(roots[0]), "--instance", str(roots[1])])
        assert list(served["roster"].instances) == [COFFEE, BOOKS]
        assert served["transport"] == "stdio"

    def test_the_launchd_mode_hands_the_built_server_to_http(self, roots, monkeypatch):
        listening = object()
        built = object()
        served = {}
        monkeypatch.setattr("dex_engine.serve.cli.build_server", lambda _roster: built)
        monkeypatch.setattr("dex_engine.serve.http.launchd_socket", lambda: listening)
        monkeypatch.setattr(
            "dex_engine.serve.http.serve",
            lambda server, sock, **rest: served.update(server=server, sock=sock, **rest),
        )
        main(
            [
                "--launchd",
                "--anchor",
                f"{roots[0]}/../{BOOKS}",
                "--instance",
                str(roots[0]),
                "--instance",
                str(roots[1]),
            ]
        )
        assert served == {
            "server": built,
            "sock": listening,
            "anchor": roots[1].resolve(),
            "served": [COFFEE, BOOKS],
        }

    def test_no_socket_from_launchd_exits_before_serving(self, roots, monkeypatch):
        def refused():
            raise OSError(3, "launch_activate_socket(Listeners): No such process")

        monkeypatch.setattr("dex_engine.serve.http.launchd_socket", refused)
        with pytest.raises(SystemExit) as excinfo:
            main(["--launchd", "--anchor", str(roots[0]), "--instance", str(roots[0])])
        assert str(excinfo.value) == (
            "dex-serve: [Errno 3] launch_activate_socket(Listeners): No such process"
        )
