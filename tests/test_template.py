"""Tests for template.py and the template tree it locates.

The wheel's own layout is the contract — pyproject force-includes the tree's
`instance/` at `dex_engine/instance`, and a command that looked anywhere else
would refresh an instance's machinery from nothing.
"""

import re
from pathlib import Path

import pytest

from dex_engine.directive import REFUSED_NEXT
from dex_engine.directives.directive_1 import ENGINE_OWNED
from dex_engine.render import surfaces
from dex_engine.run.jobs import JobKind
from dex_engine.template import bundled_template

# The repo's template tree — what the wheel bundles as dex_engine/instance.
TEMPLATE = Path(__file__).resolve().parent.parent / "instance"


class TestBundledTemplate:
    def test_is_the_instance_tree_inside_the_installed_package(self):
        found = Path(str(bundled_template()))
        assert found.name == "instance"
        assert found.parent.name == "dex_engine"


class TestClaudeMd:
    """Every instance carries this file unchanged, so it is written for all of them."""

    def lines(self) -> list[str]:
        return (TEMPLATE / "CLAUDE.md").read_text(encoding="utf-8").splitlines()

    def test_imports_the_contract_and_never_the_lens(self):
        # Whole lines: an `@path` inside a code span is only text, never an
        # import. Imported, the lens would join every session's instructions,
        # and a run writing it would be rewriting its own.
        assert [line for line in self.lines() if line.startswith("@")] == [
            "@.claude/dex-contract.md"
        ]

    def test_keeps_the_mark_directive_1_passes_over(self):
        assert ENGINE_OWNED in " ".join(self.lines())

    def test_holds_no_placeholder_for_anyone_to_fill(self):
        assert [line for line in self.lines() if re.search(r"<[^<>]+>", line)] == []


# Every text a session runs commands from: the synced template, the directive
# instructions the engine prints, and the guides fetched raw by setup.
INSTRUCTIONS = [
    *sorted(TEMPLATE.rglob("*.md")),
    *sorted((TEMPLATE.parent / "src" / "dex_engine" / "directives").glob("directive_*.md")),
    *sorted((TEMPLATE.parent / "docs").glob("*.md")),
]
_FENCE_RE = re.compile(r"^\s*```[^\n]*\n(.*?)^\s*```", re.DOTALL | re.MULTILINE)
_SPAN_RE = re.compile(r"`([^`]+)`")
# A tool owners commonly alias to another program (diff to `git diff`, ls to
# eza, cat to bat, find to fd), in command position: first in the code, or
# after a pipe, a separator or `$(`.
_ALIASED_RE = re.compile(r"(?:^|[|;&(])\s*(diff|ls|cat|grep|egrep|find)\b", re.MULTILINE)


class TestCommandsSurviveAliases:
    """A command the instructions give is run past the shell's aliases of its name."""

    def test_the_scan_reaches_every_kind_of_instruction(self):
        names = {path.name for path in INSTRUCTIONS}
        assert {"ingest-item.md", "directive_2.md", "connect.md", "start.md"} <= names

    def test_no_commonly_aliased_tool_is_invoked_bare(self):
        bare = []
        for path in INSTRUCTIONS:
            text = path.read_text(encoding="utf-8")
            fenced = [m.group(1) for m in _FENCE_RE.finditer(text)]
            spans = _SPAN_RE.findall(_FENCE_RE.sub("", text))
            bare += [
                f"{path.name}: {m.group(0).strip()}"
                for code in (*fenced, *spans)
                for m in _ALIASED_RE.finditer(code)
            ]
        assert bare == []


SKILLS = TEMPLATE / "skills"
_SKILL_FILE_RE = re.compile(r"\.claude/skills/([\w./-]+\.md)")
_REFERENCE_RE = re.compile(r"(?<![\w./-])references/[\w-]+\.md")
# How a skill's file names a reference beside it, or another skill's.
_BESIDE_RE = re.compile(r"`([\w-]+\.md)`(?: \(|, )this directory")


def section(kind: JobKind) -> str:
    """The part of a run's report that hands over one job of ``kind``."""
    payload = {"jobs": [{"kind": kind.value, "rows": [{"name": "one"}]}]}
    return surfaces.render("run-report", payload)


class TestReferencesResolve:
    """A session sent to a file that is not there improvises, and nobody sees it."""

    @pytest.mark.parametrize("kind", JobKind)
    def test_a_job_names_only_files_the_template_ships(self, kind):
        for name in _SKILL_FILE_RE.findall(section(kind)):
            assert (SKILLS / name).is_file()

    def test_a_refused_directive_names_the_filing_rubric(self):
        assert _SKILL_FILE_RE.findall(REFUSED_NEXT) == ["dex-run/references/engine-defects.md"]
        assert (SKILLS / "dex-run/references/engine-defects.md").is_file()

    @pytest.mark.parametrize(
        "path", INSTRUCTIONS, ids=lambda path: f"{path.parent.name}/{path.name}"
    )
    def test_an_instruction_names_only_files_the_template_ships(self, path):
        text = path.read_text(encoding="utf-8")
        shipped = {file.name for file in SKILLS.glob("*/references/*.md")}
        assert [n for n in _SKILL_FILE_RE.findall(text) if not (SKILLS / n).is_file()] == []
        assert [n for n in _REFERENCE_RE.findall(text) if Path(n).name not in shipped] == []
        beside = _BESIDE_RE.findall(" ".join(text.split()))
        assert [n for n in beside if not (path.parent / n).is_file()] == []

    def test_every_reference_is_named_by_something_a_run_reads(self):
        said = "".join(map(section, JobKind)) + REFUSED_NEXT
        said += "".join(path.read_text(encoding="utf-8") for path in SKILLS.rglob("*.md"))
        for reference in SKILLS.glob("*/references/*.md"):
            assert reference.name in said


class TestRunSkill:
    def test_the_scheduled_tasks_prompt_still_finds_what_it_names(self):
        # Every machine's scheduled task holds this wording, and no release
        # can change it there.
        start = " ".join((TEMPLATE.parent / "docs/start.md").read_text(encoding="utf-8").split())
        assert "Read .claude/skills/dex-run/SKILL.md and perform its Every run section" in start
        skill = (SKILLS / "dex-run/SKILL.md").read_text(encoding="utf-8").splitlines()
        assert skill[1] == "name: dex-run"
        assert "## Every run" in skill

    @pytest.mark.parametrize(
        "kind", [JobKind.BRANCH, JobKind.LEFTOVERS, JobKind.ANOMALY, JobKind.CONFLICT]
    )
    def test_a_gate_is_headed_in_its_reference_as_the_report_heads_it(self, kind):
        heading = re.findall(r"^### ([^—\n]+)", section(kind), re.MULTILINE)[0].strip()
        gates = (SKILLS / "dex-run/references/gates.md").read_text(encoding="utf-8")
        assert f"## {heading}" in gates.splitlines()

    @pytest.mark.parametrize("kind", [JobKind.CAPTURE, JobKind.PARKED, JobKind.READ])
    def test_a_job_outside_the_steps_is_found_in_the_item_procedure_by_its_heading(self, kind):
        heading = re.findall(r"^### ([^—\n]+)", section(kind), re.MULTILINE)[0].strip()
        procedure = (SKILLS / "dex-run/references/ingest-item.md").read_text(encoding="utf-8")
        assert f"**{heading}**" in " ".join(procedure.split())
