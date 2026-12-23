# Engine defects

The engine can misbehave without raising anything, and nobody reads a
scheduled run's session, so what you notice and don't file reaches no one.
This holds at every step of a run and of a health check.

## When to file

- **File when the engine misbehaved**: a report or status output contradicts
  state on disk; a documented behaviour did not happen; a report states
  something false; a verb wrote the wrong thing. The test is always "the
  engine broke its own contract".
- **Never for content or world failures**: a dead link, a paywall, a site
  blocking the fetch, a transcript the owner finds poor, a judgment you
  disagree with. The classifier and the parking lanes already handle the
  world, and none of it is an engine bug.
- **Mechanics, never content**: describe items abstractly ("an item with two
  URLs", "a unit parked waiting"), never by slug, id, URL or path. The verb
  runs the scrubber's own detectors over every public field and refuses the
  whole payload on any hit, naming each field: abstract the clause and run it
  again. The refusal is the design working, not an obstacle.

Write the payload to `cache/issue.json`: the field shapes, their bounds and
the `note` that stays on this machine are in `state-formats.md` (this
directory). Then run `bin/dex issue --file cache/issue.json`. Whatever it
answers (filed, seen again, nothing filed, refused), carry on with the run:
filing is a side errand, never a stop, and its outcome is one line in your
report.

## Two questions before `bin/dex run --done`

The engine cannot see these from inside: you are the only one who held both
sides. Answer them from the work you already did, while what you file can
still go in with it.

- Was every enrichment file there when you read an item to write it up? One
  that was promised and missing is an engine defect: file it.
- Can you account for every capture this run took in: written up, still
  listed, parked with a stated reason, or dropped at the lens verdict with its
  exclusion on record? One that vanished is an engine defect: file it.

Anything mechanical, such as ledger lines, field shapes and the counts the
engine computes, is the health check's job: never audit state files by eye.
