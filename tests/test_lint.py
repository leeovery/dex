"""Tests for lint.py: the mechanical health check."""

import dataclasses
import datetime
import json
from pathlib import Path

import pytest

from dex_engine.drivers.x import MAX_HOPS
from dex_engine.instance_map import write_map
from dex_engine.lint import (
    LintFailure,
    LintFault,
    LintOutcome,
    build_parser,
    main,
    run_lint,
)
from dex_engine.pipeline import ledger
from dex_engine.pipeline.ownership import work_identity
from dex_engine.pipeline.registry import default_drivers
from dex_engine.pipeline.run import CAP_BOUNDS
from dex_engine.pipeline.types import Cap, Instance, Job, Kind, LedgerEntry, Need, Status

DRIVERS = default_drivers()

TODAY = datetime.date(2026, 8, 20)
NOW = datetime.datetime(2026, 8, 20, 8, 0, 0, 500000, tzinfo=datetime.UTC)
ITEM = "2026-08-19-example-55ad7b"
# The tree's own instance/, whose lens.md is the seed the lens check reads
# its placeholder lines from — a source checkout bundles it nowhere else.
TEMPLATE = Path(__file__).resolve().parent.parent / "instance"
FILLED_LENS = "# dex-coffee\n\n## Reads for\nBrewing technique, recipes and gear.\n"


@pytest.fixture
def instance(instance: Instance) -> Instance:
    """The shared skeleton, stating its lens as every healthy instance does."""
    instance.lens_path.write_text(FILLED_LENS, encoding="utf-8")
    return instance


def never_cognitive(_need, _fmt=None):
    return False


def always_cognitive(_need, _fmt=None):
    return True


def lint(instance: Instance, *, is_cognitive=never_cognitive, write=False) -> LintOutcome:
    return run_lint(
        instance, is_cognitive=is_cognitive, today=lambda: TODAY, write=write, template=TEMPLATE
    )


def write_taxonomy(instance: Instance, topics=None, entities=None) -> None:
    tax = {"topics": topics or {}, "entities": entities or {}}
    (instance.state_dir / "taxonomy.json").write_text(json.dumps(tax))


def write_corpus_stub(instance: Instance, item_id: str = ITEM) -> None:
    path = instance.corpus_dir / item_id[:4] / f"{item_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nstub\n---\n")  # lint only reads stems


def write_corpus_item(
    instance: Instance, item_id: str, *, urls: list[str], media: list[str] | None = None
) -> None:
    """A parseable item — the URL-claim check reads frontmatter, not stems."""
    path = instance.corpus_dir / item_id[:4] / f"{item_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    listing = "".join(f"  - {url}\n" for url in urls)
    stated = "".join(f"  - {entry}\n" for entry in media or [])
    path.write_text(
        "---\n"
        f"id: {item_id}\n"
        "source: manual\nchannel: inbox\nshared_by: alex\ndate: 2026-08-19\n"
        f"urls:\n{listing}"
        + (f"media:\n{stated}" if stated else "")
        + "kinds: [web]\nstatus: raw\nenrichment: []\n---\n**alex**: note\n"
    )


def write_page(instance: Instance, name: str, text: str, group: str = "topics") -> None:
    path = instance.root / "wiki" / group / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def write_index(instance: Instance, text: str) -> None:
    path = instance.root / "wiki" / "index.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def page_text(*, items: int | None = 1, generated: str | None = "2026-08-01", body: str) -> str:
    fm = ["---", "topic: brewing"]
    if generated is not None:
        fm.append(f"generated: {generated}")
    if items is not None:
        fm.append(f"items: {items}")
    fm.append("---")
    return "\n".join(fm) + "\n" + body


class TestPreTaxonomy:
    def test_fresh_instance_is_clean(self, instance):
        outcome = lint(instance)
        assert outcome.exit_code == 0
        # Rendered through the health-report surface, never hand-drawn:
        # the heading opens the report and names its scale.
        assert outcome.report.startswith("## Health check — fresh instance, 0 corpus items\n")
        assert "nothing to lint" in outcome.report

    def test_stranded_corpus_without_taxonomy_is_broken_mid_ingest(self, instance):
        write_corpus_stub(instance)
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert outcome.report.startswith("## Health check — broken mid-ingest, 1 corpus item\n")
        assert "BROKEN MID-INGEST" in outcome.report
        assert f"**{ITEM}**" in outcome.report

    def test_a_long_stranded_listing_says_it_is_capped(self, instance):
        for day in range(1, 26):
            write_corpus_stub(instance, f"2026-01-{day:02d}-stranded-{day:06d}")
        outcome = lint(instance)
        assert "broken mid-ingest, 25 corpus items" in outcome.report
        assert "… and 5 more, not listed" in outcome.report


LENS_REPAIR = (
    "; the owner fills in or deletes `lens.md`, and a session writes it only when the owner "
    "asks or a directive's instructions name it"
)
PLACEHOLDER_NOTE = (
    "- **Lens note** — `lens.md` still holds the seed's placeholder text "
    "(`<what this instance takes from whatever is shared into it>`, "
    "`<what to look at hardest>`, `<what to ignore, even when it is the subject>`): until "
    "the placeholders are replaced (or the file deleted), this dex reads as general knowledge"
    f"{LENS_REPAIR}\n"
)


def seed_lens(instance: Instance) -> None:
    instance.lens_path.write_text((TEMPLATE / "lens.md").read_text(encoding="utf-8"))


class TestLens:
    """The lens is never a failure: at most a note, for a lens.md that reads as nothing."""

    def test_a_filled_lens_raises_no_row(self, instance):
        write_taxonomy(instance)
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert "Lens note" not in outcome.report

    @pytest.mark.parametrize("text", [None, "", "  \n\n"], ids=["missing", "empty", "blank"])
    def test_no_lens_is_a_general_knowledge_dex_and_no_row(self, instance, text):
        write_taxonomy(instance)
        if text is None:
            instance.lens_path.unlink()
        else:
            instance.lens_path.write_text(text)
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert "lens" not in outcome.report.lower()

    def test_the_seed_left_as_it_was_is_a_note_and_never_a_failure(self, instance):
        write_taxonomy(instance)
        seed_lens(instance)
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert f"\n{PLACEHOLDER_NOTE}" in outcome.report

    def test_the_note_opens_the_report_above_every_section(self, instance):
        write_taxonomy(instance)
        seed_lens(instance)
        report = lint(instance).report
        assert report.index("Lens note") < report.index("### Wiki")

    def test_an_unreadable_lens_is_a_note_and_never_a_failure(self, instance):
        write_taxonomy(instance)
        instance.lens_path.write_bytes(b"\xff\xfe not text")
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert (
            "- **Lens note** — `lens.md` is unreadable (UnicodeDecodeError): until it can be "
            f"read (or the file deleted), this dex reads as general knowledge{LENS_REPAIR}\n"
        ) in outcome.report

    def test_the_other_findings_still_decide_the_exit(self, instance):
        write_taxonomy(instance)
        seed_lens(instance)
        page = instance.wiki_dir / "topics" / "brewing.md"
        page.parent.mkdir(parents=True)
        page.write_text("---\ntopic: brewing\n---\nSee [[nowhere]].\n")
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "Lens note" in outcome.report

    def test_a_fresh_instance_carries_the_note_and_passes(self, instance):
        seed_lens(instance)
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert outcome.report.startswith(
            f"## Health check — fresh instance, 0 corpus items\n\n{PLACEHOLDER_NOTE}"
        )

    def test_a_fresh_instance_with_no_lens_passes_with_no_row(self, instance):
        instance.lens_path.unlink()
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert "lens" not in outcome.report.lower()

    def test_a_stranded_corpus_carries_the_note_and_fails_for_itself(self, instance):
        write_corpus_stub(instance)
        seed_lens(instance)
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "BROKEN MID-INGEST" in outcome.report
        assert PLACEHOLDER_NOTE in outcome.report


class TestMalformedTaxonomy:
    """A broken state/taxonomy.json is a lint FINDING, never a crash."""

    def test_non_object_taxonomy_is_a_loud_finding(self, instance):
        (instance.state_dir / "taxonomy.json").write_text('["not", "an", "object"]')
        write_corpus_stub(instance)
        outcome = lint(instance)  # pre-fix: AttributeError traceback
        assert outcome.exit_code == 1
        assert "TAXONOMY FAILURE" in outcome.report
        assert "expected a JSON object, got list" in outcome.report

    def test_unparseable_taxonomy_is_a_loud_finding(self, instance):
        (instance.state_dir / "taxonomy.json").write_text("{not json")
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "TAXONOMY FAILURE" in outcome.report
        assert "invalid JSON" in outcome.report


class TestMalformedEntityMembers:
    """A broken state/entity-members.json is a lint FINDING, never a bare exit."""

    def test_unparseable_entity_members_is_a_loud_finding(self, instance):
        write_taxonomy(instance)
        (instance.state_dir / "entity-members.json").write_text("{not json")
        outcome = lint(instance)  # pre-fix: a bare `Expecting value…` exit naming nothing
        assert outcome.exit_code == 1
        assert "Health check" in outcome.report  # the report rendered
        assert "ENTITY MEMBERS FAILURE" in outcome.report
        # The freshness check skips on the broken file rather than running
        # the compiler into it and misfiling the refusal as the taxonomy's.
        assert "TAXONOMY FAILURE" not in outcome.report
        assert "entity-members.json" in outcome.report
        assert "invalid JSON" in outcome.report

    def test_non_object_entity_members_is_the_same_finding(self, instance):
        write_taxonomy(instance)
        (instance.state_dir / "entity-members.json").write_text('["not", "an", "object"]')
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "ENTITY MEMBERS FAILURE" in outcome.report
        assert "expected an object of entity -> item list, got list" in outcome.report

    def test_a_string_value_is_a_loud_finding_not_an_emptied_entity(self, instance):
        # {"name": "string"} passed silently as an entity with no members:
        # the member-count checks ran against a list that was never there
        # while the file the wiki layer depends on stood broken.
        write_taxonomy(instance)
        (instance.state_dir / "entity-members.json").write_text('{"anthropic": "not-a-list"}')
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "ENTITY MEMBERS FAILURE" in outcome.report
        assert "entity 'anthropic' must map to a list of item ids, got str" in outcome.report

    def test_a_number_value_is_the_same_finding(self, instance):
        write_taxonomy(instance)
        (instance.state_dir / "entity-members.json").write_text('{"anthropic": 3}')
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "entity 'anthropic' must map to a list of item ids, got int" in outcome.report

    def test_a_list_of_nonstrings_is_the_same_finding(self, instance):
        write_taxonomy(instance)
        (instance.state_dir / "entity-members.json").write_text('{"anthropic": ["ok", 42]}')
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "ENTITY MEMBERS FAILURE" in outcome.report
        assert "entity 'anthropic' holds a non-string member (int: 42)" in outcome.report

    def test_the_correct_shape_passes_silently(self, instance):
        write_taxonomy(instance)
        (instance.state_dir / "entity-members.json").write_text(
            f'{{"anthropic": ["{ITEM}"], "empty-entity": []}}'
        )
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert "ENTITY MEMBERS FAILURE" not in outcome.report


class TestGhostMembers:
    """A member id no corpus file answers for is drift the report names.

    `bin/dex exclude` deletes the item and its state, but the taxonomy
    and entity-members lists are session-owned judgment no verb edits —
    the excluded id sat in them forever, unreported.
    """

    def test_an_excluded_id_in_uncategorized_is_a_row(self, instance):
        write_taxonomy(instance, topics={"uncategorized-shares": {"items": [ITEM]}})
        write_index(instance, "")
        outcome = lint(instance)
        assert outcome.exit_code == 0  # drift, not a hard failure
        assert "ghost members" in outcome.report
        assert f"**{ITEM}** — in topic 'uncategorized-shares'" in outcome.report

    def test_an_excluded_id_in_a_topic_is_a_row(self, instance):
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM]}})
        write_index(instance, "")
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert f"**{ITEM}** — in topic 'brewing'" in outcome.report

    def test_an_entity_member_with_no_corpus_file_is_a_row(self, instance):
        write_taxonomy(instance)
        write_index(instance, "")
        (instance.state_dir / "entity-members.json").write_text(f'{{"anthropic": ["{ITEM}"]}}')
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert f"**{ITEM}** — in entity 'anthropic'" in outcome.report

    def test_live_ids_are_silent(self, instance):
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM]}})
        write_index(instance, "")
        (instance.state_dir / "entity-members.json").write_text(f'{{"anthropic": ["{ITEM}"]}}')
        outcome = lint(instance)
        assert "ghost members (id has no corpus file" in outcome.report  # the check ran
        assert f"**{ITEM}** — in" not in outcome.report


class TestTornPassRecord:
    """A torn trailing line in state/passes.jsonl is a lint FINDING, never a bare exit."""

    def _passes_with_torn_tail(self, instance):
        write_taxonomy(instance)
        good = {"stage": "harvest", "item": ITEM, "rules": 0, "date": "2026-08-01"}
        instance.passes_path.write_text(
            json.dumps(good) + "\n" + '{"stage": "digest", "item"', encoding="utf-8"
        )

    def test_a_torn_trailing_record_is_a_loud_finding(self, instance):
        self._passes_with_torn_tail(instance)
        outcome = lint(instance)  # pre-fix: a bare ValueError exit, no report
        assert outcome.exit_code == 1
        assert "Health check" in outcome.report  # the report rendered
        assert "PASSES FAILURE" in outcome.report
        assert "passes.jsonl:2" in outcome.report  # file AND line
        assert "delete the torn line named below" in outcome.report

    def test_a_mid_file_tear_names_its_own_line_and_never_says_trailing(self, instance):
        # later appends (or a union merge) land after a torn line, so the
        # tear the row names can sit mid-file — the advice must point at
        # the named line, or it directs deleting an intact record
        write_taxonomy(instance)
        good = {"stage": "harvest", "item": ITEM, "rules": 0, "date": "2026-08-01"}
        later = {"stage": "wiki", "item": ITEM, "date": "2026-08-02"}
        instance.passes_path.write_text(
            json.dumps(good)
            + "\n"
            + '{"stage": "digest", "item"'
            + "\n"
            + json.dumps(later)
            + "\n",
            encoding="utf-8",
        )
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "passes.jsonl:2" in outcome.report
        assert "delete the torn line named below" in outcome.report
        assert "trailing" not in outcome.report

    def test_the_parseable_records_still_feed_their_checks(self, instance):
        self._passes_with_torn_tail(instance)
        outcome = lint(instance)
        assert f"**{ITEM}** — rules v0" in outcome.report  # the good line still read

    def test_a_non_object_record_is_the_same_finding(self, instance):
        write_taxonomy(instance)
        instance.passes_path.write_text("[1]\n", encoding="utf-8")
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "PASSES FAILURE" in outcome.report
        assert "passes.jsonl:1" in outcome.report

    def test_non_dict_topics_never_crashes_the_uncategorized_ledger(self, instance):
        write_corpus_stub(instance)
        (instance.state_dir / "taxonomy.json").write_text(
            json.dumps({"topics": ["uncategorized-shares"]})
        )
        write_index(instance, "")
        outcome = lint(instance)  # pre-fix: AttributeError on list.get
        assert ITEM in outcome.report  # nothing ledgered — the item is an orphan

    def test_non_string_topic_items_never_crash_staleness(self, instance):
        # A hand-mangled member list: the string member still counts, the
        # non-string one is ignored instead of a TypeError on slicing.
        newer = "2026-08-19-newer-cccccc"
        write_taxonomy(instance, topics={"brewing": {"items": [123, newer]}})
        write_corpus_stub(instance, newer)
        write_page(instance, "brewing", page_text(body=f"cite `{newer}`\n"))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert "**brewing** — 1 newer item" in outcome.report


class TestWikiChecks:
    def test_clean_instance_passes(self, instance):
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM]}})
        write_corpus_stub(instance)
        write_page(instance, "brewing", page_text(body=f"A fact `{ITEM}`.\n"))
        write_map(instance)
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert "1 corpus item · 1 page · 1 cited" in outcome.report
        assert "broken wikilinks — none" in outcome.report
        assert "map artifacts stale or missing (rerun `bin/dex map`) — none" in outcome.report

    def test_broken_vs_reserved_wikilinks(self, instance):
        write_taxonomy(instance, topics={"brewing": {"items": []}, "grinders": {"items": []}})
        write_page(
            instance,
            "brewing",
            page_text(items=None, body="See [[grinders]] and [[no-such-page]].\n"),
        )
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert outcome.exit_code == 1  # broken link
        assert "**brewing** → `[[no-such-page]]`" in outcome.report
        assert "reserved/unbuilt links (informational) — **1**" in outcome.report

    def test_bad_citation_fails(self, instance):
        write_taxonomy(instance, topics={"brewing": {"items": []}})
        write_page(
            instance,
            "brewing",
            page_text(items=None, body="Gone `2026-01-01-vanished-abc123`.\n"),
        )
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "**brewing** → **2026-01-01-vanished-abc123**" in outcome.report

    def test_shortid_citations_flagged_everywhere_including_index(self, instance):
        write_taxonomy(instance, topics={"brewing": {"items": []}})
        write_page(instance, "brewing", page_text(items=None, body="A fact `a1b2c3`.\n"))
        write_index(instance, "[[brewing]] and a stray `d4e5f6`\n")
        outcome = lint(instance)
        assert "**brewing** → `a1b2c3`" in outcome.report
        assert "**index** → `d4e5f6`" in outcome.report

    def test_orphans_respect_the_uncategorized_ledger(self, instance):
        ledgered = "2026-08-19-ledgered-aaaaaa"
        orphaned = "2026-08-19-orphaned-bbbbbb"
        write_corpus_stub(instance, ledgered)
        write_corpus_stub(instance, orphaned)
        write_taxonomy(instance, topics={"uncategorized-shares": {"items": [ledgered]}})
        write_index(instance, "")
        outcome = lint(instance)
        assert orphaned in outcome.report
        assert "items no page cites and the taxonomy does not record — **1**" in outcome.report

    def test_cited_but_unplaced_items_are_flagged(self, instance):
        # A citation is not a placement: the coverage invariant wants every
        # item in some topic's `items` or the uncategorized ledger, and the
        # orphan check only ever asks about the uncited.
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"brewing": {"items": []}})
        write_page(instance, "brewing", page_text(items=None, body=f"A fact `{ITEM}`.\n"))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert "items a page cites but no taxonomy topic records — **1**" in outcome.report
        assert f"**{ITEM}**" in outcome.report
        assert outcome.exit_code == 0  # a finding to repair, like the orphan row

    def test_a_placed_and_cited_item_is_not_unplaced(self, instance):
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM]}})
        write_page(instance, "brewing", page_text(body=f"A fact `{ITEM}`.\n"))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert "items a page cites but no taxonomy topic records — none" in outcome.report

    def test_an_uncited_unplaced_item_is_the_orphan_finding_not_this_one(self, instance):
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"brewing": {"items": []}})
        write_index(instance, "")
        outcome = lint(instance)
        assert "items a page cites but no taxonomy topic records — none" in outcome.report
        assert "items no page cites and the taxonomy does not record — **1**" in outcome.report

    def test_an_uncategorized_ledgered_citation_is_placed(self, instance):
        # uncategorized-shares is a topic like any other to the placed set:
        # a cited item resting on the ledger satisfies the invariant.
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"uncategorized-shares": {"items": [ITEM]}})
        write_page(instance, "brewing", page_text(items=None, body=f"A fact `{ITEM}`.\n"))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert "items a page cites but no taxonomy topic records — none" in outcome.report

    def test_stale_pages_count_newer_members(self, instance):
        newer = "2026-08-19-newer-cccccc"
        write_taxonomy(instance, topics={"brewing": {"items": [newer]}})
        write_corpus_stub(instance, newer)
        write_page(
            instance,
            "brewing",
            page_text(items=None, generated="2026-08-01", body=f"cite `{newer}`\n"),
        )
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert "stale pages (members newer than the page) — **1**" in outcome.report
        assert "**brewing** — 1 newer item" in outcome.report

    def test_count_drift_compares_members_not_citations(self, instance):
        # items: records the topic's MEMBER count; a page routinely cites
        # fewer items than its topic holds, and that is not drift.
        second = "2026-08-19-second-bbbbbb"
        write_corpus_stub(instance)
        write_corpus_stub(instance, second)
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM, second]}})
        write_page(instance, "brewing", page_text(items=3, body=f"cite `{ITEM}`\n"))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert "**brewing** — `items: 3`, 2 members" in outcome.report
        assert outcome.exit_code == 0  # drift is repairable, not a failure

    def test_matching_member_count_is_never_drift(self, instance):
        second = "2026-08-19-second-bbbbbb"
        write_corpus_stub(instance)
        write_corpus_stub(instance, second)
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM, second]}})
        # Cites 1 of 2 members — items: 2 is correct under member semantics.
        write_page(instance, "brewing", page_text(items=2, body=f"cite `{ITEM}`\n"))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert "item-count drift (frontmatter `items:` vs members) — none" in outcome.report

    def test_entity_pages_count_against_entity_members(self, instance):
        write_corpus_stub(instance)
        write_taxonomy(instance, entities={"anthropic": {"kind": "org", "raw": []}})
        (instance.state_dir / "entity-members.json").write_text(
            json.dumps({"anthropic": [ITEM, "2026-08-19-second-bbbbbb"]})
        )
        text = f"---\nentity: anthropic\ngenerated: 2026-08-01\nitems: 5\n---\ncite `{ITEM}`\n"
        write_page(instance, "anthropic", text, group="entities")
        write_index(instance, "[[anthropic]]\n")
        outcome = lint(instance)
        assert "**anthropic** — `items: 5`, 2 members" in outcome.report

    def test_unresolvable_pages_skip_the_count_check(self, instance):
        write_taxonomy(instance)  # no topics at all
        write_page(instance, "loose-page", page_text(items=9, body="prose only\n"))
        write_index(instance, "[[loose-page]]\n")
        outcome = lint(instance)
        assert "item-count drift (frontmatter `items:` vs members) — none" in outcome.report

    def test_body_lines_are_not_frontmatter(self, instance):
        # A body line reading `items: 99` is prose — it must never be
        # flagged, let alone "repaired".
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM]}})
        body = f"cite `{ITEM}`\nThe config sets items: 99 for the demo.\n"
        write_page(instance, "brewing", page_text(items=1, body=body))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance, write=True)
        assert "item-count drift (frontmatter `items:` vs members) — none" in outcome.report
        assert "items: 99" in (instance.root / "wiki" / "topics" / "brewing.md").read_text()

    def test_restated_facts_flagged_within_a_page(self, instance):
        write_taxonomy(instance, topics={"brewing": {"items": []}})
        a = "The canonical starting recipe is sixty grams per litre with a swirl."
        b = "The canonical starting recipe is sixty grams per liter with a swirl."
        write_page(instance, "brewing", page_text(items=None, body=f"{a}\n\n{b}\n"))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert "possible restated facts (same page, merge?) — **1**" in outcome.report

    def test_distinct_sentences_are_not_restatements(self, instance):
        write_taxonomy(instance, topics={"brewing": {"items": []}})
        body = (
            "The canonical starting recipe is sixty grams per litre of water.\n\n"
            "Grind size should move coarser whenever the brew turns bitter or harsh.\n"
        )
        write_page(instance, "brewing", page_text(items=None, body=body))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert "possible restated facts (same page, merge?) — none" in outcome.report


STALE_MAP_ROW = "map artifacts stale or missing (rerun `bin/dex map`)"


class TestMapFreshness:
    """The rendered artifacts against an in-memory recompile — byte equality."""

    def test_fresh_artifacts_are_quiet(self, instance):
        write_taxonomy(instance, topics={"brewing": {"items": []}})
        write_map(instance)
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert f"{STALE_MAP_ROW} — none" in outcome.report

    def test_missing_artifacts_are_rows_not_failures(self, instance):
        write_taxonomy(instance)
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert f"{STALE_MAP_ROW} — **2**" in outcome.report
        assert "`state/map.json` — missing" in outcome.report
        assert "`wiki/index.md` — missing" in outcome.report

    def test_a_doctored_map_is_stale(self, instance):
        write_taxonomy(instance)
        write_map(instance)
        instance.map_path.write_text(instance.map_path.read_text() + " ")
        outcome = lint(instance)
        assert f"{STALE_MAP_ROW} — **1**" in outcome.report
        assert "`state/map.json` — stale" in outcome.report
        assert "`wiki/index.md`" not in outcome.report

    def test_a_hand_edited_index_is_stale(self, instance):
        write_taxonomy(instance)
        write_map(instance)
        with instance.index_path.open("a") as index:
            index.write("\n- [[a-hand-added-line]]\n")
        outcome = lint(instance)
        assert f"{STALE_MAP_ROW} — **1**" in outcome.report
        assert "`wiki/index.md` — stale" in outcome.report
        assert "`state/map.json`" not in outcome.report

    def test_a_topic_page_added_since_the_compile_stales_the_map_only(self, instance):
        # has_page is a map fact the index does not render, so the two
        # artifacts go stale independently.
        write_taxonomy(instance, topics={"brewing": {"items": []}})
        write_map(instance)
        write_page(instance, "brewing", page_text(items=None, body="text\n"))
        outcome = lint(instance)
        assert "`state/map.json` — stale" in outcome.report
        assert "`wiki/index.md` — stale" not in outcome.report

    def test_a_synthesis_added_since_the_compile_stales_the_index_only(self, instance):
        write_taxonomy(instance)
        write_map(instance)
        write_page(instance, "brew-notes", "---\ntype: synthesis\n---\n# Q\n", group="syntheses")
        outcome = lint(instance)
        assert "`wiki/index.md` — stale" in outcome.report
        assert "`state/map.json` — stale" not in outcome.report

    def test_the_per_entry_index_rows_are_retired(self, instance):
        # A rendered index cannot drift page-by-page: an unindexed page or
        # a ghost entry is a stale index, one row, one repair.
        write_taxonomy(instance, topics={"brewing": {"items": []}})
        write_page(instance, "brewing", page_text(items=None, body="text\n"))
        write_index(instance, "[[ghost-page]]\n")
        outcome = lint(instance)
        assert "pages missing from index" not in outcome.report
        assert "ghost index entries" not in outcome.report
        assert "`wiki/index.md` — stale" in outcome.report

    def test_the_pre_taxonomy_state_keeps_its_own_outcome(self, instance):
        # BROKEN MID-INGEST travels alone — no freshness row on top of it.
        write_corpus_stub(instance)
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "BROKEN MID-INGEST" in outcome.report
        assert STALE_MAP_ROW not in outcome.report

    def test_a_malformed_taxonomy_is_not_also_a_freshness_row(self, instance):
        (instance.state_dir / "taxonomy.json").write_text("{not json")
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "TAXONOMY FAILURE" in outcome.report
        assert f"{STALE_MAP_ROW} — none" in outcome.report

    def test_a_shape_the_compiler_refuses_is_a_taxonomy_failure(self, instance):
        # The tolerant reads above the freshness check pass this shape; the
        # compiler's strict loaders are what refuse it, and the refusal
        # surfaces as the malformed-taxonomy failure it is — never a crash,
        # and never a stale row whose repair would refuse the same way.
        write_taxonomy(instance, topics={"brewing": "mangled"})
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "TAXONOMY FAILURE" in outcome.report
        assert "topic 'brewing' must be an object" in outcome.report
        assert "— stale" not in outcome.report


class TestWrite:
    def test_write_reconciles_items_to_the_member_count(self, instance):
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM]}})
        write_page(instance, "brewing", page_text(items=3, body=f"cite `{ITEM}`\n"))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance, write=True)
        assert "brewing: items: 3 -> 1" in outcome.report
        rewritten = (instance.root / "wiki" / "topics" / "brewing.md").read_text()
        assert "items: 1" in rewritten
        assert "items: 3" not in rewritten
        # A second run is clean — the reconcile converged.
        assert "item-count drift (frontmatter `items:` vs members) — none" in lint(instance).report

    @pytest.mark.parametrize(
        ("before", "after"), [({"items": 3}, {"items": 1}), ({"generated": None}, {})]
    )
    def test_write_leaves_the_rest_of_the_page_as_it_was(self, instance, before, after):
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM]}})
        body = f"cite `{ITEM}`\n\n---\nitems: 3\n---\n\nThe page's last line.\n"
        write_page(instance, "brewing", page_text(**before, body=body))
        write_index(instance, "[[brewing]]\n")
        lint(instance, write=True)
        page = instance.root / "wiki" / "topics" / "brewing.md"
        head, _, rest = page.read_text().partition("\n---\n")
        assert rest == body
        assert head.startswith("---\ntopic: brewing\n")
        assert f"items: {after.get('items', 1)}" in head

    def test_missing_closing_fence_is_a_note_never_a_claimed_repair(self, instance):
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM]}})
        broken = f"---\ntopic: brewing\nitems: 3\ncite `{ITEM}`\n"  # no closing fence
        write_page(instance, "brewing", broken)
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance, write=True)
        assert "added" not in outcome.report
        assert "no complete frontmatter fence" in outcome.report
        assert (instance.root / "wiki" / "topics" / "brewing.md").read_text() == broken

    def test_write_adds_missing_generated_date(self, instance):
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM]}})
        write_page(instance, "brewing", page_text(items=1, generated=None, body=f"cite `{ITEM}`\n"))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance, write=True)
        assert "generated: 2026-08-20 added" in outcome.report
        rewritten = (instance.root / "wiki" / "topics" / "brewing.md").read_text()
        assert "generated: 2026-08-20" in rewritten

    def test_without_write_missing_generated_is_a_note(self, instance):
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM]}})
        write_page(instance, "brewing", page_text(items=1, generated=None, body=f"cite `{ITEM}`\n"))
        write_index(instance, "[[brewing]]\n")
        outcome = lint(instance)
        assert "no generated: date" in outcome.report
        assert (
            "generated:"
            not in (instance.root / "wiki" / "topics" / "brewing.md")
            .read_text()
            .split("\n---\n")[0]
        )

    def test_write_never_touches_existing_generated_dates(self, instance):
        write_corpus_stub(instance)
        write_taxonomy(instance, topics={"brewing": {"items": [ITEM]}})
        write_page(instance, "brewing", page_text(items=1, body=f"cite `{ITEM}`\n"))
        write_index(instance, "[[brewing]]\n")
        lint(instance, write=True)
        text = (instance.root / "wiki" / "topics" / "brewing.md").read_text()
        assert "generated: 2026-08-01" in text  # the staleness reference stands


def stamped(entry: LedgerEntry) -> LedgerEntry:
    return ledger.stamp(entry, today=lambda: TODAY, now=lambda: NOW, engine_version="0.1.0")


def waiting_entry(needs: Need, unit_hash: str = "73bd784849") -> LedgerEntry:
    return LedgerEntry(
        hash=unit_hash,
        url="https://example.test/a",
        item=ITEM,
        kind=Kind.WEB,
        status=Status.WAITING,
        needs=needs,
        engine="0.1.0",
        date=TODAY,
    )


class TestParkedOrphanExemption:
    """The coverage row never fires on a correctly parked item.

    An item still owing a unit derives raw, and the ingest procedure
    forbids digesting or placing a raw item — firing steered sessions to
    ledger a still-parked item into uncategorized-shares mid-park.
    """

    ORPHAN_ROW = "items no page cites and the taxonomy does not record"

    def _uncited(self, instance, status: Status, **fields) -> None:
        write_corpus_stub(instance)
        write_taxonomy(instance)
        write_index(instance, "")
        ledger.append(
            instance.ledger_path,
            stamped(
                LedgerEntry(
                    hash="73bd784849",
                    url="https://example.test/a",
                    item=ITEM,
                    kind=Kind.WEB,
                    status=status,
                    engine="0.1.0",
                    date=TODAY,
                    **fields,
                )
            ),
        )

    def test_a_blocked_item_is_exempt(self, instance):
        self._uncited(instance, Status.BLOCKED, attempts=2, reason="HTTP 503")
        outcome = lint(instance)
        assert f"{self.ORPHAN_ROW} — none" in outcome.report

    def test_a_waiting_item_is_exempt(self, instance):
        self._uncited(instance, Status.WAITING, needs=Need.TRANSCRIBE, reason="no captions")
        outcome = lint(instance)
        assert f"{self.ORPHAN_ROW} — none" in outcome.report

    def test_a_digested_but_uncited_item_still_fires(self, instance):
        # Digested means it went through placement: its absence from the
        # taxonomy is real drift, whatever its later units are doing.
        self._uncited(instance, Status.BLOCKED, attempts=2, reason="HTTP 503")
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        (instance.digests_dir / f"{ITEM}.md").write_text("digested\n", encoding="utf-8")
        outcome = lint(instance)
        assert f"{self.ORPHAN_ROW} — **1**" in outcome.report
        assert f"**{ITEM}**" in outcome.report

    def test_a_settled_uncited_item_still_fires(self, instance):
        # Nothing outstanding: the exemption is for parked work, never a
        # blanket pass on uncited items.
        self._uncited(instance, Status.DONE)
        outcome = lint(instance)
        assert f"{self.ORPHAN_ROW} — **1**" in outcome.report


class TestStateChecks:
    def _bare_wiki(self, instance):
        write_taxonomy(instance)
        write_index(instance, "")

    def test_valid_ledger_summarized(self, instance):
        self._bare_wiki(instance)
        ledger.append(instance.ledger_path, stamped(waiting_entry(Need.TRANSCRIBE)))
        outcome = lint(instance)
        assert "ledger — **1 entry**, schema valid" in outcome.report
        assert "waiting on a capability — `transcribe` 1" in outcome.report
        assert outcome.exit_code == 0

    def test_every_waiting_unit_is_counted_and_no_other(self, instance):
        self._bare_wiki(instance)
        for entry in (
            dataclasses.replace(
                waiting_entry(Need.TRANSCRIBE, "0000000000"),
                status=Status.MANUAL,
                needs=None,
                reason="login required",
            ),
            waiting_entry(Need.TRANSCRIBE, "1111111111"),
            waiting_entry(Need.TRANSCRIBE, "2222222222"),
        ):
            ledger.append(instance.ledger_path, stamped(entry))
        assert "waiting on a capability — `transcribe` 2" in lint(instance).report

    def test_schema_failure_is_loud_and_fails(self, instance):
        self._bare_wiki(instance)
        instance.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        instance.ledger_path.write_text('{"kind": "tweet", "status": "done"}\n')
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "LEDGER SCHEMA FAILURE" in outcome.report
        assert "migration 1" in outcome.report

    def test_a_torn_line_gets_the_deletion_advice_not_the_migration_hint(self, instance):
        # An interrupted append's tear is not a schema fault: pointing the
        # owner at `bin/dex sync` sends him to a repair that cannot work,
        # while the sanctioned repair — delete the named line, and only
        # that line — went unstated for the one file it matters most on.
        self._bare_wiki(instance)
        instance.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        instance.ledger_path.write_text('{"hash": "73bd78\n')
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "LEDGER SCHEMA FAILURE" in outcome.report
        assert "enrichment-ledger.jsonl:1" in outcome.report
        assert "delete this torn line, and only this line" in outcome.report
        assert "bin/dex sync" not in outcome.report

    def test_cognitive_jobs_listed_via_the_seam(self, instance):
        self._bare_wiki(instance)
        ledger.append(instance.ledger_path, stamped(waiting_entry(Need.OCR)))
        outcome = lint(instance, is_cognitive=always_cognitive)
        assert "read these yourself (the engine cannot do them) — **1**" in outcome.report
        assert "ocr" in outcome.report
        clean = lint(instance, is_cognitive=never_cognitive)
        assert "read these yourself (the engine cannot do them) — none" in clean.report

    def test_stale_harvest_passes_flagged(self, instance):
        self._bare_wiki(instance)
        records = [
            {"stage": "harvest", "item": ITEM, "rules": 0, "date": "2026-08-01"},
            {
                "stage": "harvest",
                "item": "2026-08-19-current-dddddd",
                "rules": 1,
                "date": "2026-08-19",
            },
            {"stage": "digest", "item": ITEM, "date": "2026-08-01"},
        ]
        instance.passes_path.write_text("".join(json.dumps(r) + "\n" for r in records))
        outcome = lint(instance)
        assert "harvest passes under old rules (re-judge) — **1**" in outcome.report
        assert f"**{ITEM}** — rules v0" in outcome.report

    def test_a_pass_is_read_whatever_stands_before_it(self, instance):
        self._bare_wiki(instance)
        stale = {"stage": "harvest", "item": ITEM, "rules": 0, "date": "2026-08-01"}
        other = {"stage": "digest", "item": ITEM, "date": "2026-08-01"}
        instance.passes_path.write_text(
            "\n".join(
                ["", '{"stage": "digest", "item"', "[1]", json.dumps(other), json.dumps(stale)]
            )
        )
        assert f"**{ITEM}** — rules v0" in lint(instance).report

    def test_latest_pass_supersedes_older_ones(self, instance):
        self._bare_wiki(instance)
        records = [
            {"stage": "harvest", "item": ITEM, "rules": 0, "date": "2026-08-01"},
            {"stage": "harvest", "item": ITEM, "rules": 1, "date": "2026-08-19"},
        ]
        instance.passes_path.write_text("".join(json.dumps(r) + "\n" for r in records))
        outcome = lint(instance)
        assert "harvest passes under old rules (re-judge) — none" in outcome.report

    def test_torn_pass_record_is_loud(self, instance):
        # Loud means a failure row on the report — never a bare raise past
        # every other check (TestTornPassRecord pins the row's content).
        self._bare_wiki(instance)
        instance.passes_path.write_text('{"stage": "har\n')
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "PASSES FAILURE" in outcome.report
        assert "passes.jsonl:1" in outcome.report

    def test_digest_orphans_listed(self, instance):
        self._bare_wiki(instance)
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True)
        (item_dir / "web-abc123.md").write_text("enriched, never digested")
        outcome = lint(instance)
        assert "enrichment newer than digest" in outcome.report
        assert ITEM in outcome.report


def done_entry(
    unit_hash: str, *, item: str = ITEM, path: str | None = None, url: str | None = None
) -> LedgerEntry:
    return LedgerEntry(
        hash=unit_hash,
        url=url or f"https://example.test/{unit_hash}",
        item=item,
        kind=Kind.WEB,
        status=Status.DONE,
        engine="0.1.0",
        date=TODAY,
        path=path,
    )


class TestReferentialIntegrity:
    """A schema-valid ledger can still point at nothing — lint says so."""

    def _bare_wiki(self, instance):
        write_taxonomy(instance)
        write_index(instance, "")

    def test_entry_naming_an_excluded_item_is_named_as_excluded(self, instance):
        self._bare_wiki(instance)
        (instance.state_dir / "exclusions.tsv").write_text(
            "2024-04-11-document-library-0a7569\tpensions reference docs\n"
        )
        ledger.append(
            instance.ledger_path,
            done_entry("73bd784849", item="2024-04-11-document-library-0a7569"),
        )
        outcome = lint(instance)
        assert "ledger items with no corpus file — **1**" in outcome.report
        assert (
            "**2024-04-11-document-library-0a7569** — 1 entry (excluded on record)"
            in outcome.report
        )

    def test_a_union_merged_exclusions_record_still_answers(self, instance):
        # Two machines excluded between syncs: the union driver leaves the
        # sides' rulings out of order and a doubly-excluded id twice. The
        # record is read as a set, so the ghost row still says excluded —
        # once.
        self._bare_wiki(instance)
        excluded = "2024-04-11-document-library-0a7569"
        (instance.state_dir / "exclusions.tsv").write_text(
            f"{excluded}\tpensions reference docs\n"
            "2026-08-19-unrelated-11ff22\tads\n"
            f"{excluded}\tout of scope\n",
            encoding="utf-8",
        )
        ledger.append(instance.ledger_path, done_entry("73bd784849", item=excluded))
        outcome = lint(instance)
        assert f"**{excluded}** — 1 entry (excluded on record)" in outcome.report

    def test_entry_naming_an_unclaimed_item_is_told_apart(self, instance):
        self._bare_wiki(instance)
        ledger.append(instance.ledger_path, done_entry("73bd784849"))
        outcome = lint(instance)
        assert "ledger items with no corpus file — **1**" in outcome.report
        assert "no exclusions.tsv record, and no live corpus item lists this work" in (
            outcome.report
        )

    def test_no_cause_is_guessed_for_an_unclaimed_item(self, instance):
        # Lint establishes what it checked, never how the item went away.
        self._bare_wiki(instance)
        ledger.append(instance.ledger_path, done_entry("73bd784849"))
        outcome = lint(instance)
        assert "removed by hand" not in outcome.report
        assert "purge was interrupted" not in outcome.report

    def test_a_renamed_item_is_not_reported_as_a_ghost(self, instance):
        # Same shortid, new slug: the entry's item id is dead, but the work
        # is claimed by a live item — a rename, never a purge.
        self._bare_wiki(instance)
        renamed = "2026-08-19-example-renamed-55ad7b"
        url = "https://example.test/moved"
        write_corpus_item(instance, renamed, urls=[url])
        ledger.append(instance.ledger_path, done_entry(work_identity(url, DRIVERS), url=url))
        outcome = lint(instance)
        assert f"**{ITEM}** — 1 entry (renamed — {renamed} lists this work)" in outcome.report
        assert "no live corpus item lists this work" not in outcome.report

    def test_a_deliberate_exclusion_is_never_reported_as_a_rename(self, instance):
        # `exclude` KEEPS a line whose work a survivor shares, so a purged
        # item always has another claimant — asking the claim first made
        # every on-the-record exclusion read as a rename, asserting a cause
        # lint never established over the one the owner wrote down.
        self._bare_wiki(instance)
        url = "https://example.test/shared"
        other = "2026-08-19-bravo-222222"
        write_corpus_item(instance, other, urls=[url])
        (instance.state_dir / "exclusions.tsv").write_text(f"{ITEM}\tout of scope\n")
        ledger.append(instance.ledger_path, done_entry(work_identity(url, DRIVERS), url=url))
        outcome = lint(instance)
        assert f"**{ITEM}** — 1 entry (excluded on record — {other} shares this work)" in (
            outcome.report
        )
        assert "renamed" not in outcome.report

    def test_one_row_per_item_carries_its_entry_count(self, instance):
        # Two entries of one item rendered as two rows a reader could not
        # tell apart; one row states the multiplicity instead.
        self._bare_wiki(instance)
        ledger.append(instance.ledger_path, done_entry("73bd784849"))
        ledger.append(instance.ledger_path, done_entry("aaaaaaaaaa"))
        outcome = lint(instance)
        assert "ledger items with no corpus file — **1**" in outcome.report
        assert f"**{ITEM}** — 2 entries (" in outcome.report

    def test_a_live_item_is_never_flagged(self, instance):
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        ledger.append(instance.ledger_path, done_entry("73bd784849"))
        outcome = lint(instance)
        assert "ledger items with no corpus file — none" in outcome.report

    def test_done_entry_whose_output_is_gone_is_flagged(self, instance):
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        ledger.append(
            instance.ledger_path,
            done_entry("73bd784849", path=f"enrichment/{ITEM}/web-73bd78.md"),
        )
        outcome = lint(instance)
        assert "done entries whose output file is gone from disk — **1**" in outcome.report
        assert f"**{ITEM}** → `enrichment/{ITEM}/web-73bd78.md`" in outcome.report

    def test_an_output_that_exists_is_never_flagged(self, instance):
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        output = instance.enrichment_dir / ITEM / "web-73bd78.md"
        output.parent.mkdir(parents=True)
        output.write_text("the fetched page\n")
        ledger.append(
            instance.ledger_path,
            done_entry("73bd784849", path=f"enrichment/{ITEM}/web-73bd78.md"),
        )
        outcome = lint(instance)
        assert "done entries whose output file is gone from disk — none" in outcome.report

    def _output(self, instance, item_id: str, name: str = "web-73bd78.md") -> None:
        path = instance.enrichment_dir / item_id / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("the fetched page\n")

    def test_an_output_under_another_items_directory_is_flagged(self, instance):
        # The output is on disk and the item's derived `enrichment:` listing
        # — the markdown in ITS directory — is empty, so it shows nothing
        # while the unit is `done` and never drainable again.
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        self._output(instance, "2026-08-19-old-slug-55ad7b")
        ledger.append(
            instance.ledger_path,
            done_entry("73bd784849", path="enrichment/2026-08-19-old-slug-55ad7b/web-73bd78.md"),
        )
        outcome = lint(instance)
        assert "done entries whose output file is gone from disk — none" in outcome.report
        assert (
            "done entries whose output sits under another item's directory — **1**"
            in outcome.report
        )
        assert (
            f"**{ITEM}** → `enrichment/2026-08-19-old-slug-55ad7b/web-73bd78.md`" in outcome.report
        )

    def _renamed(self, instance, *, move_output: bool) -> tuple[str, str]:
        """A rename: the corpus file moved, the output either followed or not.

        The ledger line is untouched by design — its `item` is the
        attribution as of the day it was written and nothing heals it — so
        both checks have to resolve the owner off the corpus to say
        anything true about the path it records.
        """
        self._bare_wiki(instance)
        url = "https://example.test/moved"
        renamed = "2026-08-19-example-renamed-55ad7b"
        write_corpus_item(instance, renamed, urls=[url])
        unit_hash = work_identity(url, DRIVERS)
        name = f"web-{unit_hash[:6]}.md"
        self._output(instance, renamed if move_output else ITEM, name)
        ledger.append(
            instance.ledger_path,
            done_entry(unit_hash, url=url, path=f"enrichment/{ITEM}/{name}"),
        )
        return renamed, name

    def test_a_shared_units_output_answers_to_the_item_its_line_names(self, instance):
        # Two live items claim one URL, and the output is under the one the
        # line names — which is where the drain put it. Reading ownership
        # off the corpus alone would pick the first claimant by id and
        # report a misfiled output that is exactly where it belongs.
        self._bare_wiki(instance)
        url = "https://example.test/shared"
        first = "2026-08-19-alpha-111111"
        write_corpus_item(instance, first, urls=[url])
        write_corpus_item(instance, ITEM, urls=[url])
        unit_hash = work_identity(url, DRIVERS)
        name = f"web-{unit_hash[:6]}.md"
        self._output(instance, ITEM, name)
        ledger.append(
            instance.ledger_path,
            done_entry(unit_hash, url=url, path=f"enrichment/{ITEM}/{name}"),
        )
        outcome = lint(instance)
        assert "done entries whose output sits under another item's directory — none" in (
            outcome.report
        )

    def test_a_rename_carried_through_answers_neither_output_check(self, instance):
        # The directory moved with the corpus file, so the recorded path
        # names a directory that is gone while the file sits under the new
        # id, under the same name. Nothing is missing and nothing is
        # misfiled; the ghost row alone says the id on the line is history.
        renamed, _name = self._renamed(instance, move_output=True)
        outcome = lint(instance)
        assert f"**{ITEM}** — 1 entry (renamed — {renamed} lists this work)" in outcome.report
        assert "done entries whose output file is gone from disk — none" in outcome.report
        assert "done entries whose output sits under another item's directory — none" in (
            outcome.report
        )

    def test_a_renamed_holder_answers_for_its_unit_before_a_co_owner(self, instance):
        # The co-owner sorts first; handing it the unit reported the renamed
        # holder's own file as misfiled and named the co-owner as the rename.
        renamed, _name = self._renamed(instance, move_output=True)
        co_owner = "2026-08-19-aa-co-owner-9f8e7d"
        write_corpus_item(instance, co_owner, urls=["https://example.test/moved"])
        outcome = lint(instance)
        assert f"**{ITEM}** — 1 entry (renamed — {renamed} lists this work)" in outcome.report
        assert "done entries whose output sits under another item's directory — none" in (
            outcome.report
        )

    def test_a_rename_interrupted_before_the_directory_is_flagged_misfiled(self, instance):
        # The other half: the file stayed behind, so the live item's own
        # directory is empty and the row names the live item, which is the
        # one that cannot see its output.
        renamed, name = self._renamed(instance, move_output=False)
        outcome = lint(instance)
        assert (
            "done entries whose output sits under another item's directory — **1**"
            in outcome.report
        )
        assert f"**{renamed}** → `enrichment/{ITEM}/{name}`" in outcome.report
        assert "done entries whose output file is gone from disk — none" in outcome.report

    def test_an_output_under_its_own_item_is_never_flagged(self, instance):
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        self._output(instance, ITEM)
        ledger.append(
            instance.ledger_path,
            done_entry("73bd784849", path=f"enrichment/{ITEM}/web-73bd78.md"),
        )
        outcome = lint(instance)
        assert "done entries whose output sits under another item's directory — none" in (
            outcome.report
        )

    def test_a_gone_output_is_the_other_finding_not_this_one(self, instance):
        # "not there" and "there, but where its item cannot see it" have
        # different repairs, so a path that is simply gone answers one check.
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        ledger.append(
            instance.ledger_path,
            done_entry("73bd784849", path="enrichment/2026-08-19-old-slug-55ad7b/web-73bd78.md"),
        )
        outcome = lint(instance)
        assert "done entries whose output file is gone from disk — **1**" in outcome.report
        assert "done entries whose output sits under another item's directory — none" in (
            outcome.report
        )

    def test_a_misfiled_output_is_a_finding_not_a_failure(self, instance):
        # Same rule as its two siblings: the repair (move the directory?
        # re-fetch? finish the rename?) is judgment, not the exit code's.
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        self._output(instance, "2026-08-19-old-slug-55ad7b")
        ledger.append(
            instance.ledger_path,
            done_entry("73bd784849", path="enrichment/2026-08-19-old-slug-55ad7b/web-73bd78.md"),
        )
        assert lint(instance).exit_code == 0

    def test_a_purged_item_answers_both_checks(self, instance):
        # exclude deletes enrichment/<item>/ too; both findings are true of
        # it, and neither is suppressed by the other.
        self._bare_wiki(instance)
        ledger.append(
            instance.ledger_path,
            done_entry("73bd784849", path=f"enrichment/{ITEM}/web-73bd78.md"),
        )
        outcome = lint(instance)
        assert "ledger items with no corpus file — **1**" in outcome.report
        assert "done entries whose output file is gone from disk — **1**" in outcome.report

    def test_findings_are_reported_without_failing_the_check(self, instance):
        # `dex exclude` deliberately leaves ledger history standing, so a
        # ghost item is the designed steady state — loud, never exit 1.
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        ledger.append(
            instance.ledger_path,
            done_entry("73bd784849", path=f"enrichment/{ITEM}/web-73bd78.md"),
        )
        ledger.append(instance.ledger_path, done_entry("aaaaaaaaaa", item="2026-08-19-gone-000000"))
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert "ledger items with no corpus file — **1**" in outcome.report
        assert "done entries whose output file is gone from disk — **1**" in outcome.report

    def test_the_superseded_line_is_not_the_one_checked(self, instance):
        # Latest-per-hash: an old done line whose output was cleaned up is
        # history, not a finding, once the unit moved on.
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        ledger.append(
            instance.ledger_path,
            done_entry("73bd784849", path=f"enrichment/{ITEM}/web-73bd78.md"),
        )
        ledger.append(instance.ledger_path, stamped(waiting_entry(Need.TRANSCRIBE)))
        outcome = lint(instance)
        assert "done entries whose output file is gone from disk — none" in outcome.report


NEVER_HARVESTED = "harvest these (enrichment landed, no harvest pass on record)"


class TestNeverHarvested:
    """Never-ran must be told apart from ran-and-promoted-nothing — and read."""

    def _bare_wiki(self, instance):
        write_taxonomy(instance)
        write_index(instance, "")

    def _record_pass(self, instance, item_id: str = ITEM, rules: int = 1) -> None:
        record = {"stage": "harvest", "item": item_id, "rules": rules, "date": "2026-08-19"}
        instance.passes_path.write_text(json.dumps(record) + "\n")

    def test_a_never_run_harvest_is_a_finding_not_a_failure(self, instance):
        # The repair — run the judgment now, then record the pass — is the
        # report's business, so the finding never exits 1.
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        ledger.append(instance.ledger_path, done_entry("73bd784849"))
        outcome = lint(instance)
        assert f"{NEVER_HARVESTED} — **1**" in outcome.report
        assert f"**{ITEM}**" in outcome.report
        assert outcome.exit_code == 0

    def test_ran_and_promoted_nothing_never_fires(self, instance):
        # The pass record IS the distinction: one on file means harvest ran,
        # however little it promoted.
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        ledger.append(instance.ledger_path, done_entry("73bd784849"))
        self._record_pass(instance)
        outcome = lint(instance)
        assert f"{NEVER_HARVESTED} — none" in outcome.report

    def test_a_pass_under_old_rules_ran_and_is_the_other_finding(self, instance):
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        ledger.append(instance.ledger_path, done_entry("73bd784849"))
        self._record_pass(instance, rules=0)
        outcome = lint(instance)
        assert f"{NEVER_HARVESTED} — none" in outcome.report
        assert "harvest passes under old rules (re-judge) — **1**" in outcome.report

    def test_an_item_still_owing_a_unit_is_not_yet_owing_harvest(self, instance):
        # One outstanding unit derives `raw`, and a raw item has not reached
        # the harvest step — however long it stays parked.
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        ledger.append(instance.ledger_path, done_entry("73bd784849"))
        ledger.append(instance.ledger_path, stamped(waiting_entry(Need.TRANSCRIBE, "aaaaaaaaaa")))
        outcome = lint(instance)
        assert f"{NEVER_HARVESTED} — none" in outcome.report

    def test_a_no_source_item_owes_no_pass(self, instance):
        # A text/image-only capture seeds no units: nothing was fetched, so
        # there are no pages to read the subject rule over — its owed work
        # is description and digest, and the run report lists exactly that.
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        outcome = lint(instance)
        assert f"{NEVER_HARVESTED} — none" in outcome.report

    def test_a_media_only_landing_is_not_a_fetched_page(self, instance):
        # Media downloads and extracted assets are bytes, not pages — the
        # same reading the URL cap counts by — so they alone never put an
        # item on the hook.
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        entry = LedgerEntry(
            hash="73bd784849",
            url="https://example.test/photo.jpg",
            item=ITEM,
            kind=Kind.WEB,
            status=Status.DONE,
            engine="0.1.0",
            date=TODAY,
            job=Job.MEDIA,
            parent="aaaaaaaaaa",
            depth=1,
        )
        ledger.append(instance.ledger_path, entry)
        outcome = lint(instance)
        assert f"{NEVER_HARVESTED} — none" in outcome.report

    def test_a_renamed_items_pass_still_covers_it(self, instance):
        # Same shortid, new slug: the pass stands in the file under the old
        # id, and a full-id match would call the judgment never-run.
        self._bare_wiki(instance)
        renamed = "2026-08-19-example-renamed-55ad7b"
        url = "https://example.test/moved"
        write_corpus_item(instance, renamed, urls=[url])
        ledger.append(instance.ledger_path, done_entry(work_identity(url, DRIVERS), url=url))
        self._record_pass(instance, item_id=ITEM)  # the pre-rename id, same 55ad7b
        outcome = lint(instance)
        assert f"{NEVER_HARVESTED} — none" in outcome.report

    def test_fires_beside_the_digest_backstop_not_behind_it(self, instance):
        # An interrupted session shows on "digest these", whose repair is
        # digest → place → wiki — harvest is not in that path, so deferring
        # here would carry the skipped judgment straight through the repair.
        self._bare_wiki(instance)
        write_corpus_stub(instance)
        ledger.append(instance.ledger_path, done_entry("73bd784849"))
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True)
        (item_dir / "web-73bd78.md").write_text("landed, session died")
        outcome = lint(instance)
        assert f"{NEVER_HARVESTED} — **1**" in outcome.report
        assert "digest these (enrichment newer than digest) — **1**" in outcome.report


def capped_entry(
    unit_hash: str, *, item: str = ITEM, cap: Cap, url: str, forced: bool = False
) -> LedgerEntry:
    return LedgerEntry(
        hash=unit_hash,
        url=url,
        item=item,
        kind=Kind.WEB,
        status=Status.SKIPPED,
        cap=cap,
        forced=forced,
        engine="0.1.0",
        date=TODAY,
        via="harvest",
        parent="0000000000",
        depth=5,
        # The engine words the same bound differently per writer; the check
        # reads the typed cap and the typed override, never this.
        reason=f"{CAP_BOUNDS[cap]} {'exceeded by --force' if forced else 'reached'}",
    )


DEPTH_CAP = CAP_BOUNDS[Cap.DEPTH]
URL_CAP = CAP_BOUNDS[Cap.URL_REQUESTED]


def _cap_fire_block(report: str) -> str:
    """The cap-fire bullet and its rows, cut from the sections either side.

    Item ids repeat under the ghost-item listing, so an ordering read on the
    whole report answers about the wrong section.
    """
    return report.split("re-entry cap fires", maxsplit=1)[1].split("stored threads", maxsplit=1)[0]


class TestCapFires:
    """The ledger records cap fires for this check and no other surface."""

    def _bare_wiki(self, instance):
        write_taxonomy(instance)
        write_index(instance, "")

    def test_no_cap_fires_reads_as_none(self, instance):
        self._bare_wiki(instance)
        ledger.append(instance.ledger_path, stamped(waiting_entry(Need.TRANSCRIBE)))
        outcome = lint(instance)
        assert "re-entry cap fires (tuning signal, not an alarm) — none" in outcome.report

    def test_fires_are_counted_by_bound_and_by_item(self, instance):
        self._bare_wiki(instance)
        other = "2026-08-19-other-bbbbbb"
        fires = [(ITEM, Cap.DEPTH), (ITEM, Cap.URL_REQUESTED), (other, Cap.URL_REQUESTED)]
        for i, (item, cap) in enumerate(fires):
            ledger.append(
                instance.ledger_path,
                capped_entry(f"{i:010x}", item=item, cap=cap, url=f"https://example.test/{i}"),
            )
        outcome = lint(instance)
        assert "re-entry cap fires (tuning signal, not an alarm) — **3** across 2 items" in (
            outcome.report
        )
        assert f"`{DEPTH_CAP}` 1 · `{URL_CAP}` 2" in outcome.report
        assert f"most often: **{ITEM}** 2 · **{other}** 1" in outcome.report
        assert "↳ https://example.test/0" in outcome.report

    def test_the_bound_is_read_off_its_wording_not_the_marker_spelling(self, instance):
        # The URL bound's marker is spelled `url-requested` (what an
        # `enrich fetch` refusal writes), but the reading aggregates on the
        # bound's one wording — the marker spelling never leaks as a bound
        # of its own.
        self._bare_wiki(instance)
        other = "2026-08-19-other-bbbbbb"
        fires = [
            (ITEM, Cap.DEPTH),
            (ITEM, Cap.URL_REQUESTED),
            (other, Cap.URL_REQUESTED),
        ]
        for i, (item, cap) in enumerate(fires):
            ledger.append(
                instance.ledger_path,
                capped_entry(f"{i:010x}", item=item, cap=cap, url=f"https://example.test/{i}"),
            )
        flat = " ".join(lint(instance).report.split())
        assert "re-entry cap fires (tuning signal, not an alarm) — **3** across 2 items" in flat
        assert "by bound: `depth cap (4)` 1 · `url cap (12 per item)` 2" in flat
        assert "url-requested" not in flat

    def test_a_refusal_that_stood_is_read_whoever_asked_for_the_url(self, instance):
        # Every promotion is a URL a session named, so "who typed it"
        # separates nothing: a refusal nobody overrode is drift to read.
        self._bare_wiki(instance)
        ledger.append(
            instance.ledger_path,
            capped_entry("73bd784849", cap=Cap.URL_REQUESTED, url="https://example.test/refused"),
        )
        flat = " ".join(lint(instance).report.split())
        assert "re-entry cap fires (tuning signal, not an alarm) — **1** across 1 item" in flat
        assert "https://example.test/refused" in flat

    def test_a_fire_the_owner_waived_leaves_the_reading(self, instance):
        # `--force` is a decision already taken; reading it back as drift
        # would tell the owner their own override is the signal.
        self._bare_wiki(instance)
        ledger.append(
            instance.ledger_path,
            capped_entry(
                "73bd784849",
                cap=Cap.URL_REQUESTED,
                url="https://example.test/deepened",
                forced=True,
            ),
        )
        flat = " ".join(lint(instance).report.split())
        assert "re-entry cap fires (tuning signal, not an alarm) — none" in flat
        assert "https://example.test/deepened" not in flat

    def test_the_newest_fire_is_listed_first(self, instance):
        # Nothing supersedes a cap line, so the listing only grows: oldest
        # first would bury the fires a session can still act on.
        self._bare_wiki(instance)
        old_item = "2026-01-02-old-aaaaaa"
        new_item = "2026-08-20-new-bbbbbb"
        for i, item in enumerate((old_item, new_item)):
            ledger.append(
                instance.ledger_path,
                capped_entry(
                    f"{i:010x}", item=item, cap=Cap.URL_REQUESTED, url=f"https://example.test/{i}"
                ),
            )
        # The counts above the listing are ordered their own way, and bare ids
        # also appear under the ghost-item listing, so the ordering is read
        # inside the cap-fire block on the URLs the rows name.
        block = _cap_fire_block(lint(instance).report)
        assert block.index("https://example.test/1") < block.index("https://example.test/0")
        assert new_item in block
        assert old_item in block

    def test_a_fire_today_is_listed_even_once_the_listing_is_full(self, instance):
        # The surface caps the listing; the fire stamped today must not be
        # the one it drops.
        self._bare_wiki(instance)
        older = [f"2026-01-{day:02d}-old-{day:06d}" for day in range(1, 26)]
        newest = "2026-08-20-brand-new-ffffff"
        for i, item in enumerate([*older, newest]):
            ledger.append(
                instance.ledger_path,
                capped_entry(
                    f"{i:010x}",
                    item=item,
                    cap=Cap.URL_REQUESTED,
                    url=f"https://example.test/{i:02d}",
                ),
            )
        report = lint(instance).report
        assert "re-entry cap fires (tuning signal, not an alarm) — **26** across 26 items" in report
        block = _cap_fire_block(report)
        assert newest in block
        assert "https://example.test/25" in block
        # the oldest is what the cap drops (bare ids also appear under the
        # ghost-item listing, so the URL is what this asserts on)
        assert "https://example.test/00" not in report

    def test_a_tuning_signal_never_fails_the_check(self, instance):
        self._bare_wiki(instance)
        ledger.append(
            instance.ledger_path,
            capped_entry("73bd784849", cap=Cap.URL_REQUESTED, url="https://example.test/refused"),
        )
        assert lint(instance).exit_code == 0

    def test_an_ordinary_skip_is_not_a_cap_fire(self, instance):
        # `cap` is the marker, not the status: a skipped entry parked for
        # any other stated reason is not the cap firing.
        self._bare_wiki(instance)
        ledger.append(
            instance.ledger_path,
            LedgerEntry(
                hash="73bd784849",
                url="https://example.test/paywalled",
                item=ITEM,
                kind=Kind.WEB,
                status=Status.SKIPPED,
                engine="0.1.0",
                date=TODAY,
                reason="paywalled",
            ),
        )
        outcome = lint(instance)
        assert "re-entry cap fires (tuning signal, not an alarm) — none" in outcome.report


def write_enrichment(
    instance: Instance, name: str, frontmatter: str, body: str = "body", item: str = ITEM
) -> None:
    path = instance.enrichment_dir / item / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nurl: https://x.com/i/status/1\n{frontmatter}---\n\n{body}\n")


STANDING_SIGNALS = (
    Path(__file__).resolve().parents[1]
    / "instance"
    / "skills"
    / "dex-lint"
    / "references"
    / "standing-signals.md"
)


class TestThreadCapText:
    """The shipped guidance names the driver's bound, or it misdiagnoses.

    At 100 hops a cap hit means a cycle or a self-referencing parent, not a
    truncated thread — a session reading a stale number writes a digest note
    about a root that is not missing.
    """

    def test_the_skill_names_the_drivers_walk_up_bound(self):
        text = STANDING_SIGNALS.read_text(encoding="utf-8")
        assert f"{MAX_HOPS}-hop" in text
        assert "20-hop" not in text


class TestThreadCompleteness:
    """A half-thread reads exactly like a whole one unless something says so."""

    def _bare_wiki(self, instance):
        write_taxonomy(instance)
        write_index(instance, "")

    def test_chain_incomplete_reports_the_drivers_note(self, instance):
        self._bare_wiki(instance)
        write_enrichment(
            instance,
            "x-abc123.md",
            'chain_incomplete: "true"\nchain_note: "parent fetch failed after 3 post(s): 404"\n',
        )
        outcome = lint(instance)
        assert (
            "stored threads recorded incomplete (never cite one as whole) — **1**"
        ) in outcome.report
        assert (
            f"`enrichment/{ITEM}/x-abc123.md` — parent fetch failed after 3 post(s): 404"
        ) in outcome.report

    def test_thread_cap_hit_names_itself_without_a_note(self, instance):
        self._bare_wiki(instance)
        write_enrichment(instance, "x-abc123.md", 'thread_cap_hit: "true"\n')
        outcome = lint(instance)
        assert f"`enrichment/{ITEM}/x-abc123.md` — thread_cap_hit" in outcome.report

    def test_both_markers_report_together(self, instance):
        self._bare_wiki(instance)
        write_enrichment(
            instance, "x-abc123.md", 'thread_cap_hit: "true"\nchain_incomplete: "true"\n'
        )
        outcome = lint(instance)
        assert "thread_cap_hit + chain_incomplete" in outcome.report

    def test_a_complete_thread_is_never_flagged(self, instance):
        self._bare_wiki(instance)
        write_enrichment(instance, "x-abc123.md", "author: someone (@someone)\n")
        outcome = lint(instance)
        assert (
            "stored threads recorded incomplete (never cite one as whole) — none"
        ) in outcome.report

    def test_the_body_is_never_read(self, instance):
        # Enrichment bodies are whole transcripts; a body line that looks
        # like a marker is content, and the scan must not have seen it.
        self._bare_wiki(instance)
        write_enrichment(
            instance, "x-abc123.md", "author: someone\n", body="chain_incomplete: true"
        )
        outcome = lint(instance)
        assert (
            "stored threads recorded incomplete (never cite one as whole) — none"
        ) in outcome.report

    def test_incomplete_threads_never_fail_the_check(self, instance):
        self._bare_wiki(instance)
        write_enrichment(instance, "x-abc123.md", 'chain_incomplete: "true"\n')
        assert lint(instance).exit_code == 0

    def test_the_newest_thread_is_listed_first(self, instance):
        # Nothing clears these markers, so the listing only grows: oldest
        # first would bury the threads a session is about to cite.
        self._bare_wiki(instance)
        old_item = "2026-01-02-old-aaaaaa"
        new_item = "2026-08-19-new-bbbbbb"
        for item in (old_item, new_item):
            write_enrichment(instance, "x-abc123.md", 'chain_incomplete: "true"\n', item=item)
        report = lint(instance).report
        assert report.index(new_item) < report.index(old_item)

    def test_a_new_marker_is_listed_even_once_the_listing_is_full(self, instance):
        # The surface caps the listing; the marker stamped today must not be
        # the one it drops.
        self._bare_wiki(instance)
        older = [f"2026-01-{day:02d}-old-{day:06d}" for day in range(1, 26)]
        newest = "2026-08-19-new-bbbbbb"
        for item in [*older, newest]:
            write_enrichment(instance, "x-abc123.md", 'chain_incomplete: "true"\n', item=item)
        report = lint(instance).report
        assert "stored threads recorded incomplete (never cite one as whole) — **26**" in report
        assert f"enrichment/{newest}/x-abc123.md" in report
        # the oldest is what the cap drops (bare ids also appear under the
        # digest-orphan listing, so the path is what this asserts on)
        assert f"enrichment/{older[0]}/x-abc123.md" not in report

    def test_a_marker_set_to_false_is_not_a_marker(self, instance):
        # The driver stamps the string "true"; the field's presence says
        # nothing on its own, and a walk that completed can say so.
        self._bare_wiki(instance)
        write_enrichment(instance, "x-abc123.md", 'thread_cap_hit: "false"\nchain_incomplete: ""\n')
        outcome = lint(instance)
        assert (
            "stored threads recorded incomplete (never cite one as whole) — none"
        ) in outcome.report

    def test_a_body_that_is_not_utf8_never_hides_the_frontmatter(self, instance):
        # The scan stops at the closing fence, so a transcript full of bytes
        # no decoder accepts costs nothing and hides nothing. Slurping the
        # file would lose the marker to a decode error instead.
        self._bare_wiki(instance)
        path = instance.enrichment_dir / ITEM / "x-abc123.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            b'---\nchain_incomplete: "true"\n---\n\n' + b"pad\n" * 40000 + b"\xff\xfe\n"
        )
        outcome = lint(instance)
        assert (
            "stored threads recorded incomplete (never cite one as whole) — **1**"
        ) in outcome.report
        assert "unreadable" not in outcome.report

    def test_an_unreadable_enrichment_file_is_reported(self, instance):
        # Nothing else in lint reads enrichment files, so a file this scan
        # cannot decode is invisible everywhere unless it says so here.
        self._bare_wiki(instance)
        path = instance.enrichment_dir / ITEM / "x-abc123.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"---\nchain_incomplete: \xff\xfe true\n---\n\nbody\n")
        flat = " ".join(lint(instance).report.split())  # the surface wraps notes
        assert f"enrichment/{ITEM}/x-abc123.md: unreadable (UnicodeDecodeError)" in flat
        assert "thread completeness unknown" in flat

    def test_an_unclosed_frontmatter_fence_is_reported(self, instance):
        # What an interrupted write leaves: a marker stamped inside a
        # frontmatter block that never closes. Read as no fields at all, it
        # was indistinguishable from a clean file and vanished from the
        # report — the half-thread with it.
        self._bare_wiki(instance)
        path = instance.enrichment_dir / ITEM / "x-abc123.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '---\nurl: https://x.com/i/status/1\nchain_incomplete: "true"\n'
            'chain_note: "parent fetch failed after 3 post(s): 404"\n'
        )
        outcome = lint(instance)
        flat = " ".join(outcome.report.split())  # the surface wraps notes
        assert f"enrichment/{ITEM}/x-abc123.md: unterminated frontmatter" in flat
        assert "thread completeness unknown" in flat
        assert outcome.exit_code == 0

    def test_an_unreadable_enrichment_file_never_fails_the_check(self, instance):
        self._bare_wiki(instance)
        path = instance.enrichment_dir / ITEM / "x-abc123.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"---\n\xff\xfe\n---\n")
        assert lint(instance).exit_code == 0


def write_digest(instance: Instance, item: str, text: str) -> None:
    instance.digests_dir.mkdir(parents=True, exist_ok=True)
    (instance.digests_dir / f"{item}.md").write_text(text)


def digest_text(  # noqa: PLR0913 — one keyword per digest field the tests vary
    *,
    item: str = ITEM,
    signal: str = "high",
    topics: str = "[brewing]",
    bullets: int = 1,
    omit: str = "",
    media: str = "",
) -> str:
    """A digest's text; ``media`` goes in verbatim, so both list forms are writable."""
    fields = {"id": item, "date": "2026-08-19", "signal": signal, "topics": topics}
    fm = ["---", *(f"{key}: {value}" for key, value in fields.items() if key != omit)]
    fm += [media] if media else []
    fm.append("---")
    body = "\n".join(f"- fact number {i} with concrete specifics." for i in range(bullets))
    return "\n".join(fm) + "\n" + body + "\n"


class TestDigestShape:
    """No verb writes digests — lint is the only thing that verifies them."""

    def _bare_wiki(self, instance):
        write_taxonomy(instance)
        write_index(instance, "")

    @pytest.mark.parametrize("bullets", [1, 2, 3, 40])
    def test_any_number_of_facts_conforms(self, instance, bullets):
        # The count measures the source, not the digest: two lines of
        # tweet yield two facts and a paper yields forty.
        self._bare_wiki(instance)
        write_digest(instance, ITEM, digest_text(bullets=bullets))
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert "MALFORMED DIGESTS (the wiki layer reads these) — none" in outcome.report

    def test_no_frontmatter_fence_fails(self, instance):
        self._bare_wiki(instance)
        write_digest(instance, ITEM, "- a bare bullet list, no frontmatter\n")
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert f"**{ITEM}** — no complete frontmatter fence" in outcome.report

    def test_unclosed_fence_fails(self, instance):
        self._bare_wiki(instance)
        write_digest(instance, ITEM, f"---\nid: {ITEM}\nsignal: high\n- a fact\n")
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "no complete frontmatter fence" in outcome.report

    @pytest.mark.parametrize("field", ["id", "date", "signal", "topics"])
    def test_missing_required_field_fails(self, instance, field):
        self._bare_wiki(instance)
        write_digest(instance, ITEM, digest_text(omit=field))
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert f"**{ITEM}** — frontmatter missing {field}" in outcome.report

    def test_bogus_signal_fails(self, instance):
        self._bare_wiki(instance)
        write_digest(instance, ITEM, digest_text(signal="urgent"))
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "signal must be one of high, medium, low, got 'urgent'" in outcome.report

    @pytest.mark.parametrize("topics", ["[]", "[ ]", "[  ]", "[\t]"])
    def test_empty_topics_fails_however_it_is_spaced(self, instance, topics):
        # The emptiness of a list is not a spelling of its brackets.
        self._bare_wiki(instance)
        write_digest(instance, ITEM, digest_text(topics=topics))
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "topics is empty" in outcome.report

    @pytest.mark.parametrize("quote", ['"', "'"])
    def test_quoted_scalars_conform(self, instance, quote):
        # Digests are freehand and session-written; nothing tells the
        # session to leave a scalar bare, and to the only other reader they
        # have — a session reading YAML — a quoted scalar is the same
        # scalar. Quoted was a hard failure on a correct digest.
        self._bare_wiki(instance)
        q = quote
        write_digest(
            instance,
            ITEM,
            f"---\nid: {q}{ITEM}{q}\ndate: {q}2026-08-19{q}\nsignal: {q}high{q}\n"
            f"topics: [{q}brewing{q}]\n---\n- fact number 0 with concrete specifics.\n",
        )
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert "MALFORMED DIGESTS (the wiki layer reads these) — none" in outcome.report

    def test_a_quoted_signal_is_still_read_against_the_vocabulary(self, instance):
        # Unquoting is not laxness: the value inside the quotes is checked.
        self._bare_wiki(instance)
        write_digest(instance, ITEM, digest_text(signal='"urgent"'))
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "signal must be one of high, medium, low, got 'urgent'" in outcome.report

    def test_block_style_topics_conform(self, instance):
        # YAML's other list form, and the one a session writes by hand.
        self._bare_wiki(instance)
        write_digest(
            instance,
            ITEM,
            f"---\nid: {ITEM}\ndate: 2026-08-19\nsignal: high\ntopics:\n  - brewing\n"
            "  - coffee\n---\n- fact number 0 with concrete specifics.\n",
        )
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert "MALFORMED DIGESTS (the wiki layer reads these) — none" in outcome.report

    def test_a_topics_key_with_nothing_under_it_is_missing(self, instance):
        # A block list opened and never written is the key with no value.
        self._bare_wiki(instance)
        write_digest(instance, ITEM, digest_text(topics=""))
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert f"**{ITEM}** — frontmatter missing topics" in outcome.report

    def test_id_must_match_the_filename(self, instance):
        self._bare_wiki(instance)
        write_digest(instance, ITEM, digest_text(item="2026-08-19-elsewhere-999999"))
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert f"id is '2026-08-19-elsewhere-999999' but the file is {ITEM}.md" in outcome.report

    def test_a_digest_stating_no_facts_fails(self, instance):
        # Empty is different in kind from brief: the file holds none of
        # the one thing it exists for.
        self._bare_wiki(instance)
        write_digest(instance, ITEM, digest_text(bullets=0))
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert f"**{ITEM}** — states no facts" in outcome.report

    def test_prose_without_bullets_still_states_no_facts(self, instance):
        self._bare_wiki(instance)
        write_digest(instance, ITEM, digest_text(bullets=0) + "some loose prose\n")
        outcome = lint(instance)
        assert outcome.exit_code == 1
        assert "states no facts" in outcome.report

    def test_the_frontmatter_fault_is_reported_before_the_body(self, instance):
        # One digest, one finding — and the frontmatter is what to fix first.
        self._bare_wiki(instance)
        write_digest(instance, ITEM, digest_text(signal="urgent", bullets=0))
        outcome = lint(instance)
        assert "signal must be one of" in outcome.report
        assert "states no facts" not in outcome.report

    def test_one_bad_digest_never_ends_the_scan(self, instance):
        # Every digest is asked, and the faulty ones are asked first here by
        # id order: a scan that stopped at the first would undercount the
        # section's scale and hide every finding behind it.
        self._bare_wiki(instance)
        instance.digests_dir.mkdir(parents=True, exist_ok=True)
        unreadable = "2026-08-19-aaa-aaaaaa"
        (instance.digests_dir / f"{unreadable}.md").write_bytes(b"---\n\xff\xfe\n---\n")
        fenceless = "2026-08-19-bbb-bbbbbb"
        write_digest(instance, fenceless, "- a bare bullet list, no frontmatter\n")
        write_digest(instance, ITEM, digest_text())

        outcome = lint(instance)
        assert "### Digests — 3 digests" in outcome.report
        assert f"**{unreadable}** — unreadable (UnicodeDecodeError)" in outcome.report
        assert f"**{fenceless}** — no complete frontmatter fence" in outcome.report

    def test_no_digests_directory_is_clean(self, instance):
        self._bare_wiki(instance)
        outcome = lint(instance)
        assert outcome.exit_code == 0
        assert "MALFORMED DIGESTS (the wiki layer reads these) — none" in outcome.report
        assert "### Digests — 0 digests" in outcome.report

    def test_the_digest_section_states_how_many_digests_there_are(self, instance):
        # Every heading states its scale; this one had none, so a reader who
        # stopped at it could not tell an instance with no digests from one
        # whose digests all conform.
        self._bare_wiki(instance)
        write_digest(instance, ITEM, digest_text(bullets=2))
        second = "2026-08-19-second-bbbbbb"
        write_digest(instance, second, digest_text(item=second, bullets=1))
        outcome = lint(instance)
        assert "### Digests — 2 digests" in outcome.report
        assert "MALFORMED DIGESTS (the wiki layer reads these) — none" in outcome.report


DRIFT_ROW = "re-emit these digests (`media:` is not the media on disk)"
ENRICHED = f"enrichment/{ITEM}"


class TestDigestMediaDrift:
    """A standing digest's `media:` against the media the item carries now."""

    def _item(
        self, instance, *, stated: tuple[str, ...] = (), on_disk: tuple[str, ...] = ()
    ) -> None:
        write_taxonomy(instance)
        write_index(instance, "")
        write_corpus_item(instance, ITEM, urls=["https://example.test/a"], media=list(stated))
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True, exist_ok=True)
        for name in on_disk:
            (item_dir / name).write_bytes(b"bytes")

    def _digest(self, instance, *media: str, flow: bool = False) -> None:
        """The standing digest, stating ``media`` in whichever list form."""
        if not media:
            listing = ""
        elif flow:
            listing = f"media: [{', '.join(media)}]"
        else:
            listing = "media:\n" + "\n".join(f"  - {path}" for path in media)
        write_digest(instance, ITEM, digest_text(media=listing))

    def test_a_digest_missing_a_file_on_disk_is_flagged(self, instance):
        # The engine <=0.1.4 shape: the download landed in the enrichment
        # directory and never reached the item's frontmatter, so a digest
        # written from the frontmatter alone states no media at all — and
        # the page it feeds has no pointer to embed.
        self._item(instance, on_disk=("media-0.png",))
        self._digest(instance)
        outcome = lint(instance)
        assert f"{DRIFT_ROW} — **1**" in outcome.report
        assert f"**{ITEM}**" in outcome.report

    def test_the_drift_row_never_fails_the_check(self, instance):
        # The repair needs a session, so failing here would stop every
        # scheduled run on drift no machine can clear.
        self._item(instance, on_disk=("media-0.png",))
        self._digest(instance)
        assert lint(instance).exit_code == 0

    def test_a_digest_that_matches_the_derivation_is_not_flagged(self, instance):
        self._item(instance, stated=("media/55ad7b/photo.jpg",), on_disk=("media-0.png",))
        self._digest(instance, "media/55ad7b/photo.jpg", f"{ENRICHED}/media-0.png")
        outcome = lint(instance)
        assert f"{DRIFT_ROW} — none" in outcome.report
        assert outcome.exit_code == 0

    def test_the_legacy_flow_form_in_another_order_is_not_drift(self, instance):
        # Digests that predate the verb wrote the flow form, in whatever
        # order the session typed. Same set, same digest — comparing text
        # would route a healthy instance to a repair it does not need.
        self._item(instance, on_disk=("media-0.png", "media-1.jpg"))
        self._digest(instance, f"{ENRICHED}/media-1.jpg", f"{ENRICHED}/media-0.png", flow=True)
        assert f"{DRIFT_ROW} — none" in lint(instance).report

    def test_a_digest_naming_a_file_that_is_gone_is_flagged(self, instance):
        # Drift in the other direction: the listing outlived the file, and
        # the page embeds a path that resolves to nothing.
        self._item(instance, on_disk=("media-0.png",))
        self._digest(instance, f"{ENRICHED}/media-0.png", f"{ENRICHED}/media-1.jpg")
        assert f"{DRIFT_ROW} — **1**" in lint(instance).report

    def test_an_orphaned_download_temp_is_not_drift(self, instance):
        # `media-0.png.<random>.tmp` is half a file, so it is no part of the
        # derivation — reading it as one would flag every conforming digest
        # of an item whose download was interrupted.
        self._item(instance, on_disk=("media-0.png", "media-0.png.a1b2c3d4.tmp"))
        self._digest(instance, f"{ENRICHED}/media-0.png")
        assert f"{DRIFT_ROW} — none" in lint(instance).report

    def test_an_item_with_no_media_anywhere_is_not_flagged(self, instance):
        self._item(instance)
        self._digest(instance)
        assert f"{DRIFT_ROW} — none" in lint(instance).report

    def test_a_digest_whose_corpus_item_does_not_parse_is_not_flagged(self, instance):
        # Nothing to derive from, so nothing to compare: the missing or
        # unreadable item is the ghost and coverage rows' business.
        write_taxonomy(instance)
        write_index(instance, "")
        write_corpus_stub(instance)
        self._digest(instance, f"{ENRICHED}/media-0.png")
        outcome = lint(instance)
        assert f"{DRIFT_ROW} — none" in outcome.report
        assert outcome.exit_code == 0

    def test_a_malformed_digest_is_not_also_a_drift_row(self, instance):
        # One file, one repair — and it is the rewrite the shape failure
        # already names.
        self._item(instance, on_disk=("media-0.png",))
        write_digest(instance, ITEM, digest_text(signal="urgent"))
        outcome = lint(instance)
        assert "signal must be one of" in outcome.report
        assert f"{DRIFT_ROW} — none" in outcome.report

    def test_a_malformed_digest_earlier_in_the_scan_never_hides_drift(self, instance):
        # The shape findings and this one come off one walk of the
        # directory, and the bad file sorts first.
        self._item(instance, on_disk=("media-0.png",))
        write_digest(instance, "2026-08-19-aaa-aaaaaa", "- no frontmatter\n")
        self._digest(instance)
        outcome = lint(instance)
        assert "no complete frontmatter fence" in outcome.report
        assert f"{DRIFT_ROW} — **1**" in outcome.report


DESCRIBE_ROW = "describe these (media carried, no description written)"


class TestUndescribedMedia:
    """The advisory: media the item carries against the descriptions written."""

    def _item(
        self, instance, *, stated: tuple[str, ...] = (), on_disk: tuple[str, ...] = ()
    ) -> None:
        write_taxonomy(instance)
        write_index(instance, "")
        write_corpus_item(instance, ITEM, urls=["https://example.test/a"], media=list(stated))
        for repo_path in stated:  # only media really on disk is countable
            path = instance.root / repo_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"bytes")
        item_dir = instance.enrichment_dir / ITEM
        item_dir.mkdir(parents=True, exist_ok=True)
        for name in on_disk:
            (item_dir / name).write_bytes(b"bytes")

    def test_an_item_short_of_a_description_is_named_with_its_counts(self, instance):
        self._item(instance, stated=(f"media/{ITEM}/photo.jpg",), on_disk=("media-1.png",))
        (instance.enrichment_dir / ITEM / "media-0.md").write_text("the photo\n")
        outcome = lint(instance)
        assert f"{DESCRIBE_ROW} — **1**" in outcome.report
        assert f"**{ITEM}** — 1 of 2 described" in outcome.report

    def test_the_row_never_fails_the_check(self, instance):
        # Writing a description is a reader's act — failing here would stop
        # every scheduled run on work no machine can do.
        self._item(instance, stated=(f"media/{ITEM}/photo.jpg",))
        assert lint(instance).exit_code == 0

    def test_a_fully_described_item_produces_no_finding(self, instance):
        self._item(instance, stated=(f"media/{ITEM}/photo.jpg",), on_disk=("media-0.png",))
        for slot in (0, 1):
            (instance.enrichment_dir / ITEM / f"media-{slot}.md").write_text("described\n")
        outcome = lint(instance)
        assert f"{DESCRIBE_ROW} — none" in outcome.report
        assert outcome.exit_code == 0

    def test_an_item_carrying_no_media_is_never_named(self, instance):
        self._item(instance)
        assert f"{DESCRIBE_ROW} — none" in lint(instance).report

    def test_extraction_assets_are_not_media_owed_a_description(self, instance):
        self._item(instance, on_disk=("abc123-asset-0.png", "abc123-asset-1.png"))
        assert f"{DESCRIBE_ROW} — none" in lint(instance).report


UNRECORDED_ROW = (
    "digests naming a canonical topic that does not record them (miss or rename — judge)"
)


class TestUnrecordedTopics:
    """The placement advisory: a digest's canonical topic vs the taxonomy's items.

    Digest frontmatter is the classification made at digest time and is
    never rewritten, so most disagreement with today's filing is expected
    — only a CANONICAL name the taxonomy does not record the id under
    surfaces, as a placement miss or a rename residue for the session.
    """

    def test_a_canonical_topic_that_does_not_record_the_digest_fires(self, instance):
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": []}})
        write_corpus_stub(instance)
        write_digest(instance, ITEM, digest_text())  # topics: [brewing]
        outcome = lint(instance)
        assert f"{UNRECORDED_ROW} — **1**" in outcome.report
        assert f"**{ITEM}** → `brewing`" in outcome.report

    def test_a_candidate_name_stays_silent(self, instance):
        # A name off the taxonomy is digest-time vocabulary — the raw
        # material future topics are built from, never a finding.
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": []}})
        write_digest(instance, ITEM, digest_text(topics="[espresso-machines]"))
        assert f"{UNRECORDED_ROW} — none" in lint(instance).report

    def test_a_recorded_placement_stays_silent(self, instance):
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": [ITEM]}})
        write_corpus_stub(instance)
        write_digest(instance, ITEM, digest_text())
        assert f"{UNRECORDED_ROW} — none" in lint(instance).report

    def test_the_advisory_never_fails_the_check(self, instance):
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": []}})
        write_corpus_stub(instance)
        write_digest(instance, ITEM, digest_text())
        assert lint(instance).exit_code == 0

    def test_a_malformed_digest_is_not_asked(self, instance):
        # One file, one repair — the rewrite the shape failure names.
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": []}})
        write_digest(instance, ITEM, digest_text(signal="urgent"))
        outcome = lint(instance)
        assert "signal must be one of" in outcome.report
        assert f"{UNRECORDED_ROW} — none" in outcome.report

    def test_a_scalar_topics_value_is_read(self, instance):
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": []}})
        write_digest(instance, ITEM, digest_text(topics="brewing"))
        assert f"{UNRECORDED_ROW} — **1**" in lint(instance).report

    def test_block_form_topics_are_read(self, instance):
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": []}})
        write_digest(
            instance,
            ITEM,
            f"---\nid: {ITEM}\ndate: 2026-08-19\nsignal: high\ntopics:\n  - brewing\n"
            "---\n- fact number 0 with concrete specifics.\n",
        )
        assert f"{UNRECORDED_ROW} — **1**" in lint(instance).report

    def test_uncategorized_shares_is_canonical_too(self, instance):
        # The ledger is a taxonomy key like any other to this check: a
        # digest that judged the item low-signal, off a ledger that does
        # not record it, is the same miss-or-moved question.
        write_taxonomy(instance, topics={"uncategorized-shares": {"items": []}})
        write_digest(instance, ITEM, digest_text(topics="[uncategorized-shares]"))
        assert f"{UNRECORDED_ROW} — **1**" in lint(instance).report

    def test_a_name_stated_twice_is_one_row(self, instance):
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": []}})
        write_digest(instance, ITEM, digest_text(topics="[brewing, brewing]"))
        assert f"{UNRECORDED_ROW} — **1**" in lint(instance).report

    def test_a_mangled_topic_entry_contributes_nothing(self, instance):
        # The mangle is its own loud finding; an advisory against a list
        # that cannot be read would sit on top of it saying nothing.
        write_taxonomy(instance, topics={"brewing": "mangled"})
        write_digest(instance, ITEM, digest_text())
        outcome = lint(instance)
        assert "TAXONOMY FAILURE" in outcome.report
        assert f"{UNRECORDED_ROW} — none" in outcome.report

    def test_a_topic_defined_without_an_items_list_records_nothing(self, instance):
        # Absence reads as empty, the same reading the compiler applies —
        # a canonical topic with nothing recorded does not record this id.
        write_taxonomy(instance, topics={"brewing": {"description": "d"}})
        write_digest(instance, ITEM, digest_text())
        assert f"{UNRECORDED_ROW} — **1**" in lint(instance).report

    def test_an_earlier_malformed_digest_never_ends_the_scan(self, instance):
        # The shape findings and this advisory come off one walk of the
        # directory, and the bad file sorts first.
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": []}})
        bad = "2026-08-19-aaa-aaaaaa"
        write_digest(instance, bad, digest_text(item=bad, signal="urgent"))
        write_digest(instance, ITEM, digest_text())
        outcome = lint(instance)
        assert "signal must be one of" in outcome.report
        assert f"{UNRECORDED_ROW} — **1**" in outcome.report

    def test_rows_accumulate_across_digests(self, instance):
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": []}})
        second = "2026-08-19-second-bbbbbb"
        write_digest(instance, ITEM, digest_text())
        write_digest(instance, second, digest_text(item=second))
        assert f"{UNRECORDED_ROW} — **2**" in lint(instance).report


class TestCli:
    @pytest.fixture(autouse=True)
    def _bundled_seed(self, monkeypatch):
        """The CLI reads the seed lens from the bundled template, absent from a checkout."""
        monkeypatch.setattr("dex_engine.lint.bundled_template", lambda: TEMPLATE)

    def test_write_flag_parses(self):
        assert build_parser().parse_args(["--write"]).write is True
        assert build_parser().parse_args([]).write is False

    def test_typoed_flags_are_loud(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["--wirte"])

    def test_main_prints_the_fresh_instance_notice(self, instance, monkeypatch, capsys):
        monkeypatch.chdir(instance.root)
        main([])
        assert "fresh instance" in capsys.readouterr().out

    def test_main_exits_1_on_failures(self, instance, monkeypatch, capsys):
        monkeypatch.chdir(instance.root)
        write_corpus_stub(instance)  # stranded: no taxonomy
        with pytest.raises(SystemExit) as excinfo:
            main([])
        assert excinfo.value.code == 1
        assert "broken mid-ingest" in capsys.readouterr().out


class TestFailures:
    """Each thing that set the exit code, worded the same until the fault changes."""

    @staticmethod
    def failures(instance: Instance) -> tuple[LintFailure, ...]:
        outcome = lint(instance)
        assert outcome.exit_code == (1 if outcome.failures else 0)
        return outcome.failures

    @staticmethod
    def of(kind: LintFault, text: str) -> LintFailure:
        return LintFailure(kind=kind, text=text)

    def test_a_clean_check_has_none(self, instance):
        write_taxonomy(instance)
        assert self.failures(instance) == ()

    def test_findings_that_never_fail_the_check_are_not_among_them(self, instance):
        # An orphan, a stale map, a count that drifted, a shortid citation.
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": []}})
        write_corpus_stub(instance)
        write_page(instance, "brewing", page_text(items=7, body="Bloom first `abc123`.\n"))
        assert "shortid-shaped citations (citations are full item ids, always) — **1**" in (
            lint(instance).report
        )
        assert self.failures(instance) == ()

    def test_each_broken_link_and_bad_citation_is_one(self, instance):
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": []}})
        body = f"See [[nowhere]] and [[lost]], after `{ITEM}`.\n"
        write_page(instance, "brewing", page_text(items=0, body=body))
        assert self.failures(instance) == (
            self.of(LintFault.BROKEN_LINK, "brewing -> [[lost]]"),
            self.of(LintFault.BROKEN_LINK, "brewing -> [[nowhere]]"),
            self.of(LintFault.BAD_CITATION, f"brewing -> {ITEM}"),
        )

    def test_a_malformed_digest_is_one(self, instance):
        write_taxonomy(instance)
        write_digest(instance, ITEM, "no fence\n")
        assert self.failures(instance) == (
            self.of(LintFault.DIGEST, f"{ITEM}: no complete frontmatter fence"),
        )

    def test_a_missing_taxonomy_is_one_however_many_items_are_stranded(self, instance):
        write_corpus_stub(instance)
        one = self.failures(instance)
        write_corpus_stub(instance, "2026-08-20-another-66ad7b")
        assert self.failures(instance) == one
        assert [failure.kind for failure in one] == [LintFault.NO_TAXONOMY]

    @pytest.mark.parametrize(
        ("name", "kind"),
        [
            pytest.param("taxonomy.json", LintFault.TAXONOMY, id="taxonomy"),
            pytest.param("entity-members.json", LintFault.ENTITY_MEMBERS, id="entity members"),
        ],
    )
    def test_a_broken_judgment_file_reads_the_same_wherever_the_fault_moves(
        self, instance, name, kind
    ):
        write_taxonomy(instance)
        path = instance.state_dir / name
        path.write_text('{\n  "a": oops\n}')
        first = self.failures(instance)
        path.write_text('{\n  "b": [],\n\n    "a": oops\n}')
        assert self.failures(instance) == first
        assert first == (self.of(kind, f"{name}: invalid JSON (Expecting value): '\"a\": oops'"),)

    @pytest.mark.parametrize(
        ("name", "kind"),
        [
            pytest.param("taxonomy.json", LintFault.TAXONOMY, id="taxonomy"),
            pytest.param("entity-members.json", LintFault.ENTITY_MEMBERS, id="entity members"),
        ],
    )
    def test_two_faults_in_a_judgment_file_are_told_apart(self, instance, name, kind):
        write_taxonomy(instance)
        path = instance.state_dir / name
        path.write_text('{"topics": {"brewing": }}')
        [first] = self.failures(instance)
        path.write_text('{"topics": {}, "entities": {"acme": oops}}')
        [second] = self.failures(instance)
        assert first.kind is second.kind is kind
        assert first.text != second.text

    def test_a_shape_the_compiler_refuses_names_the_spot(self, instance):
        write_taxonomy(instance, topics={"brewing": "a string"})
        assert self.failures(instance) == (
            self.of(
                LintFault.TAXONOMY, "taxonomy.json: topic 'brewing' must be an object, got str"
            ),
        )

    def test_a_torn_ledger_line_reads_the_same_wherever_it_moves(self, instance):
        write_taxonomy(instance)
        instance.ledger_path.write_text('{"hash": "ab\n')
        first = self.failures(instance)
        instance.ledger_path.write_text('\n\n{"hash": "ab\n')
        assert self.failures(instance) == first
        [failure] = first
        assert failure == self.of(
            LintFault.LEDGER, 'enrichment-ledger.jsonl: nonconforming line: \'{"hash": "ab\''
        )

    @pytest.mark.parametrize("field", ["status", "kind"])
    def test_two_ledger_lines_with_one_bad_value_are_told_apart(self, instance, field):
        # Neither message quotes the line it refuses.
        write_taxonomy(instance)
        record = {
            "hash": work_identity("https://example.test/a", DRIVERS),
            "url": "https://example.test/a",
            "item": ITEM,
            "kind": "web",
            "status": "queued",
            "engine": "0.1.0",
            "date": "2026-08-19",
        } | {field: "nonsense"}
        instance.ledger_path.write_text(json.dumps(record) + "\n")
        [first] = self.failures(instance)
        other = record | {"item": "2026-08-20-another-66ad7b"}
        instance.ledger_path.write_text(json.dumps(other) + "\n")
        [second] = self.failures(instance)
        assert first.kind is second.kind is LintFault.LEDGER
        assert first.text != second.text

    @pytest.mark.parametrize(
        ("line", "why"),
        [
            pytest.param('{"stage": "har', "unparseable pass record", id="torn"),
            pytest.param("[1]", "pass record must be an object", id="not an object"),
        ],
    )
    def test_a_broken_pass_record_reads_the_same_wherever_it_moves(self, instance, line, why):
        write_taxonomy(instance)
        intact = '{"stage": "digest", "item": "x"}\n'
        instance.passes_path.write_text(f"{line}\n")
        first = self.failures(instance)
        instance.passes_path.write_text(f"{intact}{intact}{line}\n")
        assert self.failures(instance) == first
        assert first == (self.of(LintFault.PASSES, f"passes.jsonl: {why}: {line!r}"),)

    def test_another_torn_pass_record_is_another_fault(self, instance):
        write_taxonomy(instance)
        instance.passes_path.write_text('{"stage": "har\n')
        first = self.failures(instance)
        instance.passes_path.write_text('{"stage": "dig\n')
        assert self.failures(instance) != first

    def test_every_broken_pass_record_is_one_and_the_report_names_the_first(self, instance):
        write_taxonomy(instance)
        instance.passes_path.write_text('{"stage": "har\n[1]\n')
        assert self.failures(instance) == (
            self.of(LintFault.PASSES, 'passes.jsonl: unparseable pass record: \'{"stage": "har\''),
            self.of(LintFault.PASSES, "passes.jsonl: pass record must be an object: '[1]'"),
        )
        report = lint(instance).report
        assert "passes.jsonl:1" in report
        assert "passes.jsonl:2" not in report


class TestReconciledPages:
    """The pages ``--write`` rewrote, as the paths a commit names."""

    @pytest.fixture
    def drifted(self, instance: Instance) -> Instance:
        """One page wrong twice over, count and date, beside one already right."""
        write_taxonomy(instance, topics={"brewing": {"description": "d", "items": [ITEM]}})
        write_corpus_stub(instance)
        body = f"Bloom first `{ITEM}`.\n"
        write_page(instance, "brewing", page_text(items=7, generated=None, body=body))
        write_page(instance, "steeping", page_text(items=1, body=body))
        return instance

    def test_a_rewritten_page_is_named_once_by_its_path(self, drifted):
        assert lint(drifted, write=True).reconciled == ("wiki/topics/brewing.md",)

    def test_a_check_without_write_names_none(self, drifted):
        assert lint(drifted).reconciled == ()

    def test_a_second_write_finds_nothing_to_rewrite(self, drifted):
        lint(drifted, write=True)
        assert lint(drifted, write=True).reconciled == ()
