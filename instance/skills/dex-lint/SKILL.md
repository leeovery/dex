---
name: dex-lint
description: Health-check and repair this dex instance. Use when the owner asks for a health check, a lint, to "look it over", or periodically after a run of ingests.
---

# Health check (lint)

`bin/dex run` makes the mechanical check; the repairs are judgment.
Detail lives in `references/` in this skill's directory. Read each
reference at the step that names it, not before.

1. **Check.** Inside a run, the report already carries the check: go to
   step 2. Standalone, `bin/dex run --check` brings the instance up to date,
   runs the check and hands it to you: follow **Every run** in
   `.claude/skills/dex-run/SKILL.md` with that as its first command. It is a
   whole pass, so its list may hold other jobs, and the check waits until no
   capture or item does: do those as they come, and return here at the
   section that hands over the health check. The counts, missing dates and
   ledger lines that code can put right are already done. Everything else on
   the report is yours.

2. **Repair.** Read `lens.md` at the instance root first, whole, as the
   contract says: the repairs, the judgment sweep and the coarse-topic
   check all judge pages and topics through it, and an instance with no
   lens is a general knowledge dex. Then read `references/repairs.md` and
   fix what the report names, in the reference's order — state before wiki,
   because a broken ledger blocks the verbs the other repairs need. Never
   edit state files by hand. A **Lens note** row is not a repair: it is
   the owner's, passed on in the closing report, and `lens.md` is never
   edited for it.

3. **Standing signals.** Read `references/standing-signals.md` now and
   read both signals — counts to interpret, not a queue that drains, and
   neither fails the check.

4. **Judgment sweep** over every page you touched: cross-page
   contradictions (surface with dates), self-citation, and pages drifting
   off the lens you read at step 2, which write about an item's subject
   matter where the lens reads it for something else (a design instance's
   page on a gardening site that has wandered into plant care). In a
   general knowledge dex, which has no lens, every page is written about
   its items' own subjects, so none can drift off a lens.

5. **Coarse-topic check**: when a topic has grown unwieldy or a coherent
   sub-cluster has formed inside it, split it along the lens — create the
   finer-grained topic(s), reassign members from their digests through
   `bin/dex enrich place`, and rewrite the affected pages with
   cross-links. The index needs nothing: the place verb recompiles it.
   The taxonomy is flat; a "subtopic" is just a sharper topic.

6. **Re-apply `wiki/pins.md`** (the owner's hand-corrections) after any
   page regeneration — pins always win. Pins target pages' claims only:
   `wiki/index.md` is rendered by `bin/dex map` and is unpinnable — a
   correction to the catalog is a correction to the taxonomy, made
   through `bin/dex enrich place`.

7. **Reconcile the counts.** Three questions, answered from what the
   check already put in front of you — a checklist, not an audit:
   corpus items, digests, and total taxonomy memberships tell one
   consistent story (every live item digested or parked, every digest's
   item alive, every membership backed by an item — the report's own
   rows should already account for any gap); an owner-visible config
   change since the last check produced the effect it implies (media
   turned back on means rested media drained); and nothing the report
   claims contradicts what you saw on disk while repairing. A
   discrepancy no lint row explains is an engine defect — file it per
   dex-run's `references/engine-defects.md`, then carry on.

8. **Log and close.** Append a `wiki/log.md` line — `## [YYYY-MM-DD]
   lint | <what the check found>` — even when it found nothing. The op word
   is `lint` exactly: `bin/dex run` reads this line to tell that the check
   was done and when the next is due. Then run `bin/dex run --done`, which
   commits and pushes the repairs, and carry on as **Every run** says. The
   closing report gives the findings and fixes in plain words — no jargon.
