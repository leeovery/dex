# Per-item procedure

One item = media → harvest → lens verdict → digest → place → wiki →
receipt, and a drop at the lens verdict ends it there. Never skip steps;
never invent inputs. All commands run from the instance root. Code writes
frontmatter and state; you write prose and judgment.

`bin/dex run` has already made the item from its capture and fetched what
its links and files hold: captions, articles, READMEs, papers, threads,
transcripts, document text. What the item file is, and which of its fields
ever change, is in `schema.md` (this directory). A capture that made no item
is settled as **Captures that made no item** says, at the end, and a parked
source as **Healing** does.

An item on the list may be one a dead session left part done, or one that
lost a page since its digest. The list says that writing up is owed, never
that harvest or the verdict ran, so take it through all the steps in order.

Before the first item this session, read `lens.md` at the instance root,
once: it is this instance's lens, the owner's statement of what it reads
for, taken whole as the contract says, and every judgment below reads the
item through it. When the file is missing or empty, or reads as no lens
for a reason the contract gives, the instance is a general knowledge
dex: there every judgment reads the item for its general substance, the
facts the source yields and the subject it is about.

## 1. Media and cognitive-floor work (judgment)

For a media capture the primary source is the media itself, so view it
and write its description: what it depicts, all legible text (OCR), and,
wherever the lens reads for them, style, palette, composition, typography
and layout. This is the media's "transcript"; make it substantive
enough to stand in for the media in text-only contexts. Write the text to
a file and let the verb place it:

```
bin/dex enrich item describe <item-id> --of <file> --file cache/description.md
```

`--of` names the file described: a path the item's `media:` states
(`media/<id>/photo.jpg`), or the bare name of a download in
`enrichment/<id>/` (`media-0.png`). Only a file the item carries is
accepted — the same reading the describe queue counts — so an extraction
asset (`<hash6>-asset-<n>.<ext>`) is refused: it owes nothing. The text is
the judgment; the `enrichment/<id>/media-<n>.md` slot, the first line
naming the file, and the item's `enrichment:`/`status` refresh are the
engine's. Never hand-write `media-<n>.md`: a hand-written description
leaves the item's derived frontmatter — its `enrichment:` listing and
`status` — stale until the next verb touches the item.

One description per media file — an item carrying three gets three, and
the verb takes the next free slot each time (slots are counted, never
paired: capture media carries no slot at all, which is why the engine's
first line is what names the file). Describing a file again rewrites its
standing description in place — how a revised reading lands. A markdown
file the item carries owes one too: nothing transcribes or extracts it,
so read it and write a summary — the read is the point, and the
description is what proves it happened. The engine counts descriptions
against media files and lists any item short of one under **Describe
this media** on the run's report, and **Describe these** on `bin/dex enrich
status` and the health check, until the count is met. It is a backlog, not
news: an item listed there may be long written up, and then the missing
descriptions are all it owes.

`discarded-media-<n>.md` in an enrichment directory is a retired
description: the file it described is gone (a migration found the bytes
were never media and deleted them), so it was renamed out of the family
the describe row counts, text untouched. It is a record of what a URL
once answered with, not a description of anything the item carries —
never cite it as one, and leave it alone. If media later lands in that
slot, the describe row reappears and you write a fresh description the
ordinary way.

For a cognitive job the report listed (a document no extractor reads, a
scanned PDF): read the file directly, write the enrichment as
`enrichment/<id>/<kind>-<hash6>.md` — `hash6` is the first 6 characters
of the ledger row's `hash` (grep `state/enrichment-ledger.jsonl` for the
URL) — then close the loop:

```
bin/dex enrich mark <url> done --path enrichment/<id>/<file>
```

`mark` takes custody of the file you name: a unit's enrichment stands at
one name, `<kind>-<hash6>.md` under the item that owns it, so a file
written under any other name moves there, the ledger records that name,
and the confirmation says where it went. It stays where you wrote it only
where it is not the unit's page enrichment to move — a `media-<n>.md`
description, a file that is not markdown or lies outside `enrichment/`,
or one recording another URL — or where the unit's own name already holds
a file that is not the unit's own copy.

Closing the loop is what retires the unit's earlier output: where the kind
was corrected mid-fetch (a page that turned out to be a PDF), `mark` drops
the superseded `<old-kind>-<hash6>.md` once the file you named is on disk,
so the item is left holding one enrichment for the unit, not two.

The next list names the item for writing up once no other source of it is
owed.

## 2. Harvest: the subject rule (judgment, engine-bounded)

Goal: the item's enrichment holds the primary artifacts of its subject,
gathered the same way whatever this instance's lens is, so the lens
verdict and the digest judge the item on everything there was to find. At
each fetched page, promote links that are **primary artifacts of the
item's subject**: the project's repo, its homepage, its docs, the paper,
the pages of a site that hold its substance. Links that *leave* the
subject (similar-projects lists, blogrolls, footers) are never promoted,
at any depth.

The lens never narrows harvest, because a link is chosen before its page
is read: skipping one because the lens reads for something else throws
away what nobody has seen yet, and reading through the lens is the
digest's work, once everything has landed. The lens may add to harvest: a page its angle
needs that the subject rule alone would pass over, such as the pricing
page for a business lens or more of a site's rendered pages for a design
lens.

There is no hop-counting rule: depth is bounded mechanically by the engine
(depth 4, 12 URLs per item), and the subject rule is the judgment inside
those bounds. A shared site root or topic index is navigation whose
substance lives in its pages, so harvest is how the item reaches them: a
thin landing page whose substance sits on /pricing or /docs is the subject
rule applied to the site's own pages, while a small site's root can be the
content itself, with nothing further to promote.

Promote via:

```
bin/dex enrich fetch <item-id> <url> [...]
```

— ledgered as children with provenance. **Never** add promoted URLs to the
item's `urls:` frontmatter: that list is capture provenance (what was
shared) and is immutable after ingest; what was fetched is a ledger fact.
Complete the cognitive steps for whatever the fetch report names. A
refusal at a cap is already answered on that report and kept in the ledger
for the health check, so nothing you write restates it. Then
record the pass — even when nothing was promoted ("ran and promoted
nothing" must be distinguishable from "never ran"):

```
bin/dex enrich pass <item-id> --stage harvest
```

## 3. Lens verdict (judgment: the only drop)

Once the item's content has landed (its enrichment, its media
descriptions and whatever harvest promoted), ask one question of it, read
together with the owner's note: through this instance's lens, is there
anything here? The verdict follows harvest because the substance is often
one link away, like a post whose whole point is the article it links to,
so judge the item by everything harvest brought in, never by a site root
or an index page alone.

In a general knowledge dex the question is whether the item has any
substance, so the only drop there is content with nothing in it at all,
such as chatter.

If there is anything, however little, the item goes on to its digest: a
thin yield is a `signal: low` digest, perhaps filed in
`uncategorized-shares`, and never a drop. If there is nothing, drop the
item through the exclude verb, with a reason in lens terms that says what
the content is and why nothing in it reads through this lens, never
naming another instance it might suit. Write the record to
`cache/exclusions.json`:

```json
[{"id": "<item-id>", "reason": "<what it is, and why the lens finds nothing in it>"}]
```

```
bin/dex exclude cache/exclusions.json
```

The verb records the drop in `state/exclusions.tsv` and removes the item
with everything it left behind: its media, enrichment, digest, pass
records and ledger entries (the full behaviour is in `state-formats.md`,
this directory). A dropped item gets no digest,
placement, wiki work or receipt, and the run's closing report names it with
its reason.

Nothing is dropped for its subject: a gardening site shared into a design
instance is read for its design, because the owner sharing it here has
already decided it belongs. The drop is for an item that yields nothing
through the lens, which means a share into the wrong instance or content
with nothing in it, like chatter or a one-line complaint about a tool.
The verdict judges only content that actually landed, and what could not
be read is never evidence that nothing is there, so the verdict never
reaches:

- content the engine could not reach, such as a paywall, a blocked fetch
  or a dead link, which is a fetch problem for the parking lanes and the
  heal procedure below, never a drop;
- an aspect the lens reads for that the capture could not carry, such as
  a page's look when only its text landed, which is a capture gap like a
  paywall and never a drop: the item goes on to its digest from what
  landed and the owner's note;
- an item with a source the engine still retries, or that waits on a
  provider or on your own look at it, which gets no verdict yet, just as it
  gets no digest;
- an item never digested with nothing to read but its own note, because
  every source was given up on and left: it stays unwritten, and nobody
  judges what nobody could read;
- an item some of whose sources were left that way: it goes on to its digest
  from what did land, since the rest might have held what the lens reads for;
- an item whose every unit is dead or skipped, or whose landed content
  only points at a unit that never landed: it goes on to its digest from
  the owner's note and whatever did land (step 4), and the lens never
  drops it.

The verdict is yours alone, in a scheduled run and an attended session
alike: make it without asking the owner, and never skip an item or leave
it waiting for someone else to decide. An item that already holds a
digest is past its verdict, so a re-fetch or a requeue goes straight on
to step 4.

## 4. Digest (judgment — the values ARE the judgment; the verb writes it)

Read the enrichment fully — including viewing any media — then write the
judgment as JSON and let the engine serialize it:

```json
{"id": "<item-id>", "signal": "high", "topics": ["agent-architecture"],
 "entities": ["claude-code"],
 "facts": ["one standalone fact per fact the source yields through the lens", "..."]}
```

```
bin/dex enrich item digest --file cache/digest.json
```

`signal`, `topics`, `entities` and the facts are the judgment; the fence,
the field order and the bullets are the engine's, so a digest cannot come
out malformed. Never hand-write `state/digests/<id>.md`. The item's `date`
and `media:` are the engine's to derive from the item and its enrichment —
passing either is refused. Full shape in `state-formats.md` (this directory).

Extract the facts the source yields through this instance's lens, with
enough about its subject to say what the item is, and choose its topics
along the lens too. Judge `signal` by the same measure: a design mockup
with no product behind it is thin evidence to a business lens and rich
material to a design one. In a general knowledge dex, extract the facts
the source yields about its own subject, choose topics along that
subject, and judge `signal` by how much substance the source carries.

Each fact carries concrete specifics and reads without the source in front
of you. No target count: a rich paper earns many bullets and a two-line
tweet earns two, and padding to a number invents facts. Interpretive
context lives here, not in item bodies. Topics: canonical names from
`state/taxonomy.json` when it exists; otherwise 2–5 kebab-case candidates.
Revising a digest later is the same call with a new payload — the file is
rewritten whole. The verb records the digest pass itself — the
confirmation says so — so there is no separate pass command to run here.

A parked item still exists — provenance and note were captured at ingest —
but gets no digest or wiki work while the engine still retries a source of
it, or one waits on a provider or on your look at it. Don't force it: the
run lists the item once that is over, and `bin/dex enrich status --item
<id>` says what it is still owed.

A source the engine gave up on, and a session then looked at and left, holds
the item up no longer. The run lists it for writing up from what did land,
its own photo or file included, so a photo shared with a paywalled link is
written up from the photo. The item's row names each source that was left
and why. Digest what is there, and draw from that row a fact saying what
could not be read and why, so that no page takes the digest for the whole. If
the source ever lands, the item is listed again. Only an item never
digested whose every source was left, with nothing to read but its own note,
is not listed: it stays unwritten, and the report names it.

An item whose every unit is dead or skipped is not parked: a terminal
unit that landed no content owes nothing, so the item owes only its
description and digest, and both come from the owner's note. The run's
report says so ("dead or ruled out" covers the mixed case), and lists the
item until its digest pass is recorded; recording that pass is what clears
it.

A rerun that closes dead or skipped with its page gone from disk has
taken that page from the item — a healing migration deleted an output
it proved wrong, and the source was gone when re-fetched. A digest
written before then states what is gone, so once the item owes no other
unit the run lists it until a digest pass is recorded since, whatever
else the item holds. A digest from before pass records were kept does not
clear it.

## 5. Place (judgment — the values ARE the judgment; the verb writes it)

Placement is stated as JSON and applied by the engine — never by editing
`state/taxonomy.json` or `state/entity-members.json` by hand:

```json
{"place": [{"id": "<item-id>", "topics": ["agent-architecture"],
            "entities": ["claude-code"]}]}
```

```
bin/dex enrich place --file cache/placement.json
```

The judgment is unchanged — what to place where, and when a topic exists
at all; the fence between you and the engine moved, exactly as it did
for digests. On the first placement pass of a fresh instance the verb
creates the file: define `uncategorized-shares` and any first topics in
the same payload's `topics` section and place the item — early items may
land in `uncategorized-shares` until pages are justified. A corpus with
no taxonomy is the state lint reads as BROKEN MID-INGEST and fails on,
so the file exists from the first placed item onward.

Topics break along the lens: from the same shares, a design instance
grows topics like typography and landing-page layout, where a marketing
instance files them under social proof and sales copy.

Create a new topic only once several items justify a page; the
several-items rule governs page creation, never whether
`state/taxonomy.json` exists. When you do create one, sweep the existing
digests (`state/digests/`) for items that belong to it — including
`uncategorized-shares` — and move them in with `place` plus `unplace` in
the one payload: a new topic usually reveals items that were previously
overlooked or coarsely filed.
Full payload shape — definitions, moves, drops, and what the verb
refuses — in `state-formats.md` (this directory).

## 6. Wiki (judgment — synthesis is the point)

Write every page from the lens's angle, so that it says what this
instance reads its items for: what a design does, how a business makes
money, what a piece of copy achieves.

Splice cited sentence(s) into affected pages — rewrite-not-append when
"current state" changes. Pages citing a media item should usually embed it
(relative image links). `wiki/index.md` needs nothing — it is rendered by
the engine, and step 5's `place` already recompiled it. Set `generated:`
to today on every page you rewrite, because lint never moves an existing
date and reads a page older than its newest member as stale. Append a
`wiki/log.md` line. Then `bin/dex enrich pass <item-id> --stage wiki`.

Citation rules:

- **Citations are full item ids, always** — backticked
  `YYYY-MM-DD-<slug>-<shortid>`, everywhere, the index included. A bare
  backticked shortid is a malformed citation and lint flags it as such.
- **Re-fetched item (same id)** — a rerun or a re-enrichment: grep the
  pages citing that id and *revisit those sentences* — rewrite in place
  where the content changed. Never splice additions for an already-cited
  id; that is how reruns breed restated facts.
- **Same fact from a new source** — add the citation to the existing
  sentence; don't write a new sentence.

## 7. Receipt (mechanical rendering)

Render the item's receipt through the surface — never hand-draw it. Write
`cache/receipt.json`:

```json
{"surface": "ingest-receipt",
 "payload": {"item": "<id>", "title": "...", "fetched": 3, "parked": 1,
             "signal": "high", "topics": ["..."], "pages": ["..."],
             "notes": ["..."]}}
```

then `bin/dex render --file cache/receipt.json`. In an attended session,
emit the rendered receipt verbatim — it is the owner's confirmation. In
a scheduled run the render is the item's record in the transcript; the
run's closing report carries the item to the owner in its own shape.

## Healing (manual entries — judgment, closed through the verb)

The list's **Judge what is parked** section names these. A `manual` entry
parks for a stated reason (a paywall, a thin extraction,
a 402, eight failed attempts over about three days). Where judgment can
rescue it — you can fetch the page with your own tools, read the content,
transcribe the source — write the enrichment file beside the mechanical
outputs — as `enrichment/<id>/<kind>-<hash6>.md`, the name `mark` moves it
to whatever you call it — and **always end by writing the ledger through
the sanctioned verb**:

```
bin/dex enrich mark <url> done --path enrichment/<id>/<file>
bin/dex enrich mark <url> skipped --reason "<why it stays unfetched>"
```

One you can neither rescue nor rule out stays as it is. `bin/dex run --done`
takes it as looked at and left, and lists it again only when its status or
its reason changes. Its item is then written up from whatever else landed
(step 4), so leave one only once you have tried what you can.

A row tagged `resting`, on `bin/dex enrich status`, is not a manual park and
owes no heal: `media_fetch: none` parks it, and the engine fetches it again once
the owner turns media back on. Leave it as it stands.

A row tagged `no provider will appear — you read this one` is the
cognitive floor: the capability it waits on has no mechanical provider
for that format, so you are the provider. Read the source, write the
enrichment file, and close it with `mark done --path` exactly as above.
Nothing else will ever move it — the run lists the same units under
**Read these yourself**.

The ledger must match reality when the session ends — a hand-heal that
skips `mark` recreates the incident this pipeline was rebuilt to end.
Never hand-append to any `state/*.jsonl`; the verbs are the only writers.

## Captures that made no item

The list's **Settle these captures** section names each with its reason.
Every capture becomes an item, whatever its subject, because the owner
sharing it here is the curation: nothing is judged at the door, and whether
it holds anything is the lens verdict's question. Read the capture and the
reason, then:

- **The item already exists.** The same link was shared twice in one day.
  Read the item that stands. If it already says everything this capture
  says, the capture is spent. Otherwise make a second item, with a `--slug`
  that tells the two apart.
- **Its staged file can never be fetched.** Where its note says something,
  take the frontmatter out of the capture, leave the note as the owner wrote
  it, and make the item from that. Where it carries no note, nothing is left
  to keep. Either way the closing report names the capture and says its file
  was lost, so that the owner can share it again.
- **Its `media:` line names no `media/<id>/<name>` file.** Point it at the
  file where `media/` holds it, and make the item. Where it is nowhere,
  settle the capture as one whose file can never be fetched.
- **It will not read.** Mend what stops it, changing none of the owner's
  words, and make the item.

```
bin/dex enrich item new inbox/<capture>.md --shared-by "<name>" [--slug <slug>]
```

`--shared-by` is whoever saved it, the author of the commit that added the
capture: `git log --diff-filter=A --format=%an -- inbox/<capture>.md`. The
slug derives from the note, then the URL's path tail. Apart from a clash,
pass `--slug` only when the capture itself gives a better name than that: a
note that buries the subject, a URL tail that is an opaque id.

Only then delete the capture file. Git history keeps it, and its content
lives on in the corpus. `bin/dex run --done` commits both, fetches what the
item links to, and lists it for writing up.
