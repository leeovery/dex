# Corpus item schema

One markdown file per item (a shared resource, a capture, or a pasted chunk of
knowledge). Body is the original message or note text, verbatim — including
surrounding commentary, which is often the most valuable part (why it mattered
to the person who saved it). `bin/dex run` creates an item from every
capture, and `bin/dex enrich item new` from one it could not; never freehand,
because code computes the id and writes the frontmatter, so a malformed item
cannot exist. Frontmatter:

```yaml
---
id: 2026-08-18-rag-eval-harness-a1b2c3      # YYYY-MM-DD-<slug>-<shortid>; shortid = sha1 of a stable key, first 6 hex
source: inbox                               # inbox | manual | <exporter name, e.g. discord>
channel: inbox                              # channel / space name; `inbox` for captures
shared_by: Alex                             # display name as seen in the source
date: 2026-08-18                            # date shared (capture timestamp / message timestamp, ISO)
urls:
  - https://www.youtube.com/watch?v=...     # capture provenance — what was SHARED, verbatim;
                                            #   immutable after ingest (promoted URLs live in the ledger only)
kinds: [youtube]                            # youtube | x | instagram | github | paper | podcast | web | file | image | text
attachments:                                # backfill exports only: provenance — the exporter's own
  - raw/discord/general/assets/photo.png    #   paths under raw/, materialized into media/<id>/ by normalize
reactions: 5                                # backfill exports only: total reaction count, when > 0
status: raw                                 # raw | enriched — engine-owned
enrichment: []                              # engine-owned: filenames under enrichment/<id>/
media:                                      # media captures and materialized backfill attachments:
  - media/a1b2c3/20260818-101530.jpg        #   repo-relative paths (media/<id>/..., LFS-tracked)
---

<original message / note text, verbatim>
```

## Derivation rules

- `id` shortid — from a stable key, computed by the engine: exporter message
  id for backfills; `manual/<canonical-url>` for link captures
  (`manual/<capture-filename>` when there's no URL); for media captures the
  id is the `media/<id>/` directory name, fixed when the binary was filed
  and keyed by the capture, never the file's name: sha1 of
  `asset/<asset-id>` when `bin/dex inbox` materializes a staged asset, of
  `inbox/<capture-filename>` when the dex-capture skill files its own.
  Media filed under the older rule (sha1 of `media/<filename>`) keeps its
  directory.
- The id, slug included, is fixed at creation, before anything is fetched, so
  a page's or a video's title never shapes it. A title learned later is no
  reason to rename: the better name belongs in the digest and on the pages
  that cite the item.
- The body is the owner's note, verbatim, and stays that way. What a linked
  video is or how a thread relates is interpretation, and belongs in the
  digest.
- `kinds` — pattern-only detection at creation, **provisional forever**: the
  enrichment ledger is authoritative for what a URL actually was. `text` when
  the body itself is the knowledge; `image`/`file` when the item's primary
  source is captured media (`file` = a document format the extract queue
  handles).
- `source` — `inbox` for captures (the dex-capture skill writes the same
  files the phone shortcut does), exporter name (e.g. `discord`) for
  backfills. Every source goes through the same pipeline and carries the
  same weight; nothing about a source implies age or importance.
- `status` / `enrichment` — engine-owned and derived, never hand-edited: the
  listing from the files under `enrichment/<id>/`, the status from the
  ledger — `enriched` only once every unit the item owns has landed (or is
  confirmed gone or deliberately skipped), `raw` while any is still owed.
  A rerun (a landed unit fetched again, by a migration's reseed or by
  `enrich fetch` on the item's own landed URL) is not owed while its earlier
  landing still stands on disk, so the item keeps its status while the rerun
  drains or retries; a retry of a unit that never landed is fresh work.
  An item with no units derives its status from the enrichment directory
  instead (`raw` while it is empty, `enriched` once anything is there). So a
  text-only share stays `raw` even after its digest lands, and a media
  capture flips to `enriched` when its description file lands, digest or
  not: an owed description or digest is the run's list to carry, never the
  status's.
  `enrichment: []` on an `enriched` item is not a fault: a URL two captures
  share is fetched once, its output lands under whichever item hit first,
  and the listing names only the item's own directory. `bin/dex enrich
  status --item <id>` is where the shared unit shows.
  After creation these are the ONLY two frontmatter fields that ever change.
- `urls` is immutable capture provenance. Harvest-promoted URLs are ledger
  entries (`via: harvest`), never frontmatter edits.
- `media` — the files the item's own work units are seeded from: capture media
  as `bin/dex inbox` materialized it, and for backfills each local attachment
  copied out of the export into `media/<item shortid>/<file name>`. Derived at
  normalize time, so a re-run heals it; `attachments` is provenance only.
- Threaded replies that add substance are appended to the parent item's body
  with an attribution line, not split into separate items (backfills; for
  X threads the driver's walk-up puts thread context in the enrichment).
- The schema is identical across every instance — no instance-specific
  fields. Only the content differs.

## What is deliberately NOT in the schema

- No trust field — trust is derived at synthesis time from date + source + kind.
- No topic/tags — topics are the wiki layer's job; tagging at ingest bakes in a
  taxonomy before the corpus can reveal one.
