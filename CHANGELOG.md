# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.4.0] - 2026-12-23

Scheduled runs now do the routine work in code and call on Claude only for what needs reading and judgment.

💥 Breaking
- Runs now do nothing on a machine without git-lfs, so install it and make sure it's on the run's PATH.

✨ Added
- `bin/dex run` does the parts of a run that need no judgment and lists what's left for Claude, and `bin/dex run --done` checks, commits and pushes that work — a night with nothing new makes no commit.
- A job that can't be finished is set aside after three tries and reported as an engine issue if issue reporting is on, so it doesn't keep coming back.
- Runs stop before building on a wrong branch, a half-finished merge or a file that won't read, and list it to be put right.
- Only one run can work in an instance at a time.
- Ask for a health check at any time with `bin/dex run --check`.

🔧 Changed
- An item with a source that can't be read is now written up from whatever did arrive, noting what's missing.
- The weekly health check runs in code and brings in Claude only when something fails or there is something to judge.
- A capture that can't be brought in or turned into an item no longer stops the run — the others still go through.
- Uncommitted files that no run can account for are now committed as found and named in the report, instead of stopping the run.
- A run that updates its own instructions now rereads them and carries on, instead of ending there.
- A run may now repair a `state/config.json` that won't read, where the intended setting is unambiguous.
- Entries added to `wiki/log.md` on two machines now merge without a conflict.

🐛 Fixed
- A source arriving later on the same day as an item's digest now gets the item listed to be written up again.
- A staged file that fails to go into Git LFS is no longer left behind where it could be committed into git history.

## [0.3.0] - 2026-12-17

One shared dex server on macOS means every Claude Code session reaches your dex through a single background process instead of starting its own.

💥 Breaking
- `dex-connect` now exits non-zero when any client fails to write, naming the failed client while the other clients' lines still print — scripts that relied on a zero exit despite a failure must handle the error.

✨ Added
- On macOS, `dex-connect` installs one shared dex server for Claude Code that launchd starts on first connection at `127.0.0.1:47811` — it files Claude Code's entry only once the server answers, and a failed connect restores the job the machine had.
- Sync moves a Mac already connected to Claude Code onto the shared server by itself, once the anchor instance is on the running release — a failed move leaves Claude Code on its own server and is retried after a day or on the next release.
- The shared server stops after 15 minutes with nothing open and restarts on the anchor's release when its pin moves, so syncs reach it without a manual restart.
- Every tool result and refusal carries a notice for each instance it draws on that is pinned to a different release than the server runs, including pins that are missing or unreadable.
- The sync report gains a "Shared server" line saying what the move did or why it failed, and failures are filed as engine issues.
- Sync flags a shared-server job whose plist or anchor has gone, and reloads the job if launchd reports it unloaded.

🔧 Changed
- Captures into the same instance now take turns, so two sessions never race on its git index.
- Re-running `dex-connect` from another session leaves a running shared server alone and unloads wait for the old job to exit.
- `claude mcp` and `launchctl` calls give up after 30 seconds, so an unattended sync can't hang.
- `dex-connect`'s PATH no longer includes folders specific to one run, so repeated runs write the same job.

🐛 Fixed
- The sync gap check now understands the shared server's entry, reporting a missing job, unserved instance or missing anchor instead of misreading it.

## [0.2.14] - 2026-11-28

🐛 Fixed

- Engine commands and `dex-sync` re-exec now run on Python 3.14 instead of the newest interpreter on the machine — avoids install failures when a brand-new Python has no `onnxruntime` wheels yet.

## [0.2.13] - 2026-10-13

✨ Added
- Link-only X posts keep their link, followed by the title and description of the link preview, when stored beside other content — harvest no longer loses the post's only pointer.
- Docs sites built on Starlight's Expressive Code and on Mintlify now extract with their code blocks, captions and paragraphs intact.

🔧 Changed
- Muted videos (no audio stream) are now treated as holding no speech instead of being passed to a transcriber, where they failed with a raw ffmpeg error.
- `./mutate run` now uses four workers at low priority (`DEX_MUTATE_CHILDREN` sets the count) so an audit no longer starves the machine.

🐛 Fixed
- Stalled downloads no longer hold a run for most of an hour — connections and bodies now have wall-clock deadlines and a minimum transfer rate, and a stalled fetch parks as blocked with the reason stated.
- Truncated media downloads under a size limit now fail as truncated instead of landing as a partial file marked done.
- Code blocks framed in `<figure>` elements are no longer dropped from extracted pages, and their captions stay as label lines.
- Headings inside a `<summary>` no longer come out with a doubled `## ##` marker or a subtitle welded to the title.
- Starlight heading permalinks (`Section titled “…”`) are no longer stored under every heading, and short headings are no longer lost with their wrapper.
- Paragraphs written as `<span data-as="p">`, and the callouts and file names beside them, are no longer lost or split mid-sentence.
- A shorter markdown alternate that is missing sections of the page is no longer preferred over the full extraction.

## [0.2.12] - 2026-10-07

🐛 Fixed
- Transcription works again with PyAV 19 — its removal of `metadata_errors` made every clip's speech check fail with a TypeError, and the dependency is now capped below 19.
- Scanned pages no longer reject a whole PDF — `firecrawl-anydoc` is capped below 0.2.4, which failed the entire document when any one page needed OCR.

🔧 Changed
- `trafilatura` is capped below 2.3 — its newer extraction mangles KaTeX math and drops text after code in loose lines, so stored pages stay stable until the bump is vetted.
- A daily "fresh dependencies" check runs the test suite against the newest allowed dependency releases, mailing the maintainer when an upstream update would break instances.

## [0.2.11] - 2026-10-07

🔧 Changed
- Blocked fetches now back off between tries instead of retrying every run — the first retry waits at least half an hour, waits grow to most of a day, so rate limits have time to lift.
- Blocked units get eight attempts (up from five) over about three days before parking for judgment.
- Run and status reports show when a blocked unit's next try falls due, and runs name the blocked units still waiting out their backoff.

🐛 Fixed
- Units an earlier engine gave up on after fewer than eight blocked attempts, and that never landed, get a fresh start via a new migration (21) — queued again, or waiting for transcription again.

## [0.2.10] - 2026-09-29

✨ Added
- Pages served as markdown or plain text (a docs site's `.md` pages, its `llms.txt`) are stored exactly as served, titled by their opening heading — JSX examples, generic types like `Callback<T>` and blank lines survive instead of being parsed as HTML.
- Oversized served text is cut at one million characters with a line saying where the rest is — a site's `llms-full.txt` no longer lands as a multi-megabyte enrichment file.

🔧 Changed
- Wayback rescues of a markdown page keep the archived text as served rather than running it through HTML extraction.

🐛 Fixed
- A video post parked and transcribed in the same run is counted once in the run report, not twice as done and waiting.
- A post's first enrichment file, landed after its park, is reported as new rather than as a rewrite.
- A post parked twice in one run shows a single row in the waiting section, in the state the run left it.
- Markdown docs pages with no tags no longer park as thin extractions.

## [0.2.9] - 2026-09-29

🔧 Changed
- Fetching a URL that another item already holds now says why it was refused — a unit still owed is reported as owed, and a landed one as already enriching.

🐛 Fixed
- Articles with no findable body container (where trafilatura fell back to plain paragraphs) now keep their headings and lists.
- Another item's fetch of a URL whose unit closed dead, skipped, or done with nothing landed now requeues it under its owner, instead of refusing it.
- A renamed item keeps its shared fetch unit on rerun instead of it moving to a co-owner and being written twice.
- Lint no longer reports a renamed holder's file as misfiled under its co-owner.
- The park note for an unfetchable fetch URL now includes the cause.

## [0.2.8] - 2026-09-28

✨ Added
- Directive 3 repairs what engine 0.2.2's re-reads and x-post transcripts left in stored content — each page is kept, restored from git history, or merged, and transcripts that aren't speech are taken out.
- Directives can name the `dex-enrich` verbs their own work runs, and only those verbs run while the directive is pending.

🔧 Changed
- `dex-enrich item digest` now runs while a directive that permits it is pending, so digests drawn from replaced content can be revised in place.
- Directives no longer ask a session to delete a tracked file, since unattended permissions refuse it.
- A directive stopped by a refused permission is now filed as an engine defect, like any other failure to complete.
- Directive instructions tell sessions to save output under `cache/` inside the instance, not a shared directory such as `/tmp`, so two instances' runs on one machine no longer read each other's files.

## [0.2.7] - 2026-09-28

🐛 Fixed
- A fetched GitHub file or X code listing that itself contained a code fence no longer closes the wrapper early and reads the rest of the content inside out.
- A notebook cell's own fence lines no longer break the fence wrapped around it — same fix, shared by all three drivers.
- The run report now also names an item whose rerun took a page away since its last digest, alongside items that lost every page, so it's clear a new digest is owed.

## [0.2.6] - 2026-09-28

✨ Added
- A post's video is checked for speech before any transcriber hears it — a silent screen recording, music clip, or muted video no longer comes back with invented text.

🔧 Changed
- A shared unit's rewrite (a new transcript, digest, or media file) now credits every item that shares its URL, not just the one holding the file on disk.
- A transcript with no actual letters or digits (just emoji or symbols) is now treated as no speech, whether from whisper-api or whisper-local.

## [0.2.5] - 2026-09-28

✨ Added
- Description files are now recognized in every shape seen in the field (path headings, prose, front matter), not just the two formats known before — older instances' descriptions pair with their files correctly instead of orphaning.
- Fenced-code and blob-text fetches from GitHub (gists, repo files, READMEs) that exceed the size cap now end with a line saying how much was kept and where to find the rest, instead of cutting off silently.
- Extracted pages now repair code blocks whose line breaks live only in the page's stylesheet (Shiki/Prism-style renderers), and set code blocks apart from surrounding prose so neither the code nor the text around it gets glued together or dropped.
- Pinecone-style embedded notebook records in a page's declared markdown source are now rendered as their actual code and output cells instead of raw JSON.

🐛 Fixed
- GitHub content truncation now cuts at a line boundary rather than mid-line, and counts length in characters rather than bytes so multi-byte text isn't over-counted.

## [0.2.4] - 2026-09-27

🐛 Fixed

- Reruns that re-fetch a page to identical content no longer make the item look newer than its digest, which was sending sessions to re-digest pages nothing had actually changed.
- A `mark ... done` heal now moves its file to the unit's own name so every reader and future healing migration can find it, instead of leaving it wherever the session typed the path.
- Media re-downloads whose CDN re-signed or moved a URL no longer store a byte-identical duplicate picture and owe it a second description.
- An item that lost its only page to a rerun (e.g. a healing migration that deleted a disproven output) is now correctly flagged as owing a digest, instead of silently dropping off both the run report and the digest backstop.
- Corrected-kind reruns (e.g. web → PDF) now redetect and land the new kind properly instead of getting stuck on the earlier kind's stored copy.
- `enrich fetch` on a unit that never landed is now treated as fresh work rather than a rerun, so a first-ever retry isn't mistaken for a page loss.

## [0.2.3] - 2026-09-27

🐛 Fixed

- Videos deleted when a transcript landed on the same post are given back — the file and its description are restored from git history instead of assuming the transcript covers what was shown.
- Transcripts no longer delete the video they were drawn from — the downloaded video and its description now stay alongside the transcript.
- Heal reruns queued by earlier releases are cancelled once their stored copy still stands, so months-old content is no longer re-fetched from the live web and sometimes replaced with a worse reading.

## [0.2.2] - 2026-09-27

✨ Added
- GitHub links now resolve to what they actually point at — directories list a README and contents, raw links and release/attachment downloads pull the real file, and links to commits, wikis, releases and other unrouted pages park instead of silently returning the repo's README.
- A doc page that declares the markdown it was rendered from is stored from that source, keeping tables and code blocks that HTML extraction used to lose.
- Article extraction now preserves scroll-wrapped tables and code blocks (Mintlify-style docs), renders MathML/KaTeX and LaTeXML formulas as TeX, and rebuilds LaTeXML's span-based tables and equation layouts instead of dropping them.
- A long-form X article now renders its code blocks, links, embedded posts, dividers and figures, and pools its images alongside the post.
- An X post's video is transcribed, with its text joining the transcript the way a podcast or reel's does.
- Session captures now suffix their filename with a random code to avoid colliding with other machines' commits, and inbox-staged media is keyed by the asset id rather than the file name so repeated filenames no longer collide.
- Four healing migrations (15–18) requeue units the old GitHub dispatch, X driver, and article extractor previously read incorrectly, so existing instances catch up without a fresh capture.

🔧 Changed
- A rerun (migration reseed or `enrich fetch` on an existing URL) that fails now keeps the previously stored copy instead of overwriting it with a dead/parked outcome, and reports what the re-fetch met.
- A rerun that re-parks for transcription keeps its already-landed transcript and lands only the refreshed notes around it, rather than losing the transcript.
- Media slot assignment is now keyed by each unit's own recorded output path instead of its ledger position, preventing one unit's re-download from overwriting a different unit's file.
- `enrich compact` now preserves a requeued unit's last landing record alongside its live queued line, so reruns don't lose track of which file is theirs.
- An item's `raw`/`enriched` status and related coverage checks now treat a rerun whose earlier landing still stands as not owed, instead of holding the item back until the rerun redrains.

🐛 Fixed
- The GitHub driver no longer misreads `user-attachments` links as a repo, blob links to directories as an error, or `issues/new` as issue "new".
- A media unit corrected to a different kind (or downloaded again) no longer leaves its earlier output stale in the item's enrichment listing.

## [0.2.1] - 2026-09-25

🔧 Changed
- A sync that rewrites CLAUDE.md, the contract, or a skill now ends the run in progress instead of leaving it on stale instructions — the sync report tells you to commit, pull/push, and stop, and the next run continues under the new instructions with nothing needed from you.
- `lens.md` is no longer imported into CLAUDE.md — it's read as data by the specific steps that judge through it, so a sync that writes it is never mistaken for a session rewriting its own instructions.
- A directive a run can't complete now says plainly that the next run retries it unattended, asking nothing of the owner — no permission change, no manual command.
- Lint and the ingest skill now say explicitly to set a rewritten wiki page's `generated:` date to today, since lint never moves an existing date on its own.

## [0.2.0] - 2026-09-25

✨ Added
- Directives: numbered, engine-shipped judgment tasks that run unattended on an instance's own files after every pull, with `bin/dex directive list|show|done` to inspect and record them.
- The lens: every instance now reads through `lens.md`, a free-form owner statement of what it takes from what's shared into it, replacing the old scope list — a dex with no lens is a general knowledge dex that reads everything for its plain substance.
- Directive 1 rehomes an owner's existing CLAUDE.md into `lens.md` and moves Discord server/channel facts into `state/config.json`'s new `discord` key; directive 2 rewrites `README.md` from the engine's template.
- `bin/dex directive`, wired through the standard entry-point/shim/README plumbing, joins the command set.

🔧 Changed
- CLAUDE.md is now identical and engine-owned across every instance (imports the contract and `lens.md`); sync only overwrites it once git history holds the previous copy, leaving an uncommitted edit untouched with a note on the report.
- Harvest no longer narrows by lens — everything a page's subject rule would promote still gets fetched, and the lens verdict judges what landed only after harvest completes.
- `bin/dex exclude` now drops an item's media files, pass records, and everything else it left behind (not just corpus/enrichment/digest/ledger), still refusing the batch whole if a corpus file needed to settle ownership can't be read.
- Capture and inbox routing ask the owner which instance a save belongs to instead of judging it from content or scope.
- `dex-inbox` and README join prompts read the GitHub repo from the stored `origin` remote URL rather than `git remote get-url`, so `insteadOf` rewrites (mirrors, local paths) no longer hide the real repository.
- `bin/dex inbox`, `normalize`, `enrich`, and `exclude` now refuse up front while any directive is pending, pointing at `bin/dex directive list`.
- `dex-new` seeds `lens.md` and `README.md` from shared templates and records every shipped directive as already done on a fresh instance.
- Sync and lint reports gain a non-failing **Lens note** when `lens.md` still holds the seed's placeholder text or can't be read, and a **Directives pending** section listing what's left to perform.
- The MCP server's connect-time instructions and steering prose now route by each instance's lens instead of its scope, and read `lens.md` rather than CLAUDE.md.

🐛 Fixed
- `docs/connect.md` invocations of `ls` and `find` now run via `command` so a shell alias of either name can't change their behavior during setup.

## [0.1.17] - 2026-09-16

🔧 Changed

- The `bin/dex` shim now launches by the pinned commit instead of the tag, skipping a network resolve on every command — and reads its pin next to itself rather than the working directory, fixing chat clients that launch `serve` from elsewhere.
- Sync now writes both the tag and its commit into `.dex-engine-pin`, backfilling the commit onto any pin an older sync left tag-only.

## [0.1.16] - 2026-09-11

🐛 Fixed

- Descriptions of media files migration 13 renamed or deleted are now re-pointed or retired instead of left orphaned — a rewritten reading no longer stacks a second description beside a stale one that nothing finds again.
- New migration 14 repairs instances that already ran migration 13, re-pointing descriptions of renamed files and retiring descriptions of deleted ones to `discarded-media-<n>.md`.
- The describe verb now finds a description to rewrite by the file name in its first line rather than an exact header match, so pre-verb descriptions with their own trailing prose are matched instead of duplicated.

## [Unreleased]

🐛 Fixed
- Migration 13 moved media out from under the descriptions written against it and left them standing — a renamed file's description still named the old spelling, and a deleted file's description was left with a report line asking the session to "rewrite or remove" it, which no verb could do. Migration 13 now moves the description with the file, and **migration 14** repairs what it already left behind: a description whose file was renamed is re-pointed to the new name, and one whose file is simply gone is retired to `discarded-media-<n>.md` — out of the family the describe row counts, text untouched.
- Why it mattered: the name in a description's first line is the only tie between a description and the file it covers. Unmoored, `describe` stops finding it (so a revised reading lands in a second slot with the stale one still counted beside it), the describe row reads zero media against one description as met (so no report, status listing or health check names it again), and a file landing in that slot later silently inherits a reading of bytes that are gone.
- `dex-enrich item describe` now finds a standing description by the file its first line names rather than by matching that line whole, so a description written before the verb existed is rewritten in place instead of leaving a stale reading beside the new one.

## [0.1.15] - 2026-09-11

✨ Added
- `dex-enrich item describe` writes a media file's description from a text file, taking the next free slot and refreshing the item's frontmatter in one call — no more hand-writing `media-<n>.md`.
- Migration 13 repairs media files kept by the old unchecked download path: empty or HTML/XML/JSON bodies saved as "done" media are requeued for re-fetch, and files whose bytes don't match their extension (e.g. AVIF saved as `.png`) are renamed and their digests re-pointed automatically.

## [0.1.14] - 2026-09-02

✨ Added
- Instagram carousels that mix a video with images now keep the stills — they land as media alongside the transcript instead of being silently dropped.
- Migration 12 re-walks every previously-fetched instagram post whose images were dropped by the old parking behaviour, recovering the lost stills.
- Migration 11 repairs Google Chat (gspace) items that collided on an exported attachment filename — each affected item now points at its own file's bytes instead of a copy of a different attachment.

🐛 Fixed
- Capability-parked units (e.g. a post waiting on transcription) that carry media no longer risk losing it — that media is now ledgered and downloaded like any other content.

## [0.1.13] - 2026-09-01

✨ Added
- New `dex-map` command compiles a topic/entity/relation map into `state/map.json` and renders `wiki/index.md` from it, replacing the hand-maintained index.
- New `dex-enrich place` command writes taxonomy and entity-membership changes from a JSON payload instead of hand-edited files, validated whole and refused whole on any error.
- MCP server gains `topics`, `entities` and `graph` tools for reading the compiled map, plus `state/map.json` as an attached resource.
- Lint gains a placement advisory: flags digests naming a canonical topic the taxonomy doesn't record the item under.
- Migration 10 compiles `state/map.json` and `wiki/index.md` for existing instances at sync time.

🔧 Changed
- Lint's index checks (pages missing from index, ghost index entries) are replaced by a single map/index freshness check — a byte diff against a recompile.
- `dex-serve`'s `fetch` and `page` tools now return only page/digest bodies, never frontmatter, and `fetch` surfaces a digest's `signal` separately from its facts.
- `dex-serve` search snippets and hits no longer match against digest frontmatter, only the fact body.
- The MCP `graph` tool's default view is capped to keep responses readable, with `around`, `min_weight` and `full` to widen it.

🐛 Fixed
- `dex-exclude` now recompiles the map and index after purging items, so stale entries no longer linger in derived artifacts.

## [0.1.12] - 2026-08-31

🔧 Changed
- Instagram carousels and X threads now pool up to 100 media files instead of truncating at 4, since those files are the post itself, not embedded extras.
- Extraction assets (embedded images) keep the tight 4-file cap unchanged — only carousel/thread downloads got the pooled bound.

🐛 Fixed
- A one-time migration reseeds Instagram/X media that the old 4-file cap wrongly refused on existing instances, and re-walks truncated Instagram posts to discover slides that were never even fetched.

## [0.1.11] - 2026-08-31

✨ Added
- Connect Claude Code to your dexes, not just the desktop app — `dex-connect --client code` files the server at user level so every Claude Code session on the machine can search and capture into your dexes.
- A page URL whose body turns out to be an image, SVG, or other picture now re-detects to the media stage instead of being extracted as garbage text.
- Sync's report now flags a connected server whose launcher no longer exists on disk ("broken"), separately for each chat client.

🔧 Changed
- `dex-connect` now writes every chat client found on the machine by default, skipping (and reporting) any that aren't installed rather than failing outright.
- Sync's chat-connection gap is now reported per client instead of a single combined line, so being connected in one client no longer hides a gap in another.
- `docs/connect.md` and `docs/start.md` walk through connecting both the desktop app and Claude Code, asking about each one separately.

🐛 Fixed
- A stated media path that names no file on disk now parks as a manual item instead of vanishing silently or being miscounted as a pending description.
- MPEG sync-frame detection no longer misidentifies a UTF-16 page body as an MP3 when deciding whether a body IS media.

## [0.1.10] - 2026-08-30

✨ Added
- `dex-serve` and `dex-connect`: reach dex from the Claude desktop app's chat — ask questions, get answers with citations, and save links or notes into an instance's inbox, all without opening a folder session.
- `dex-serve` exposes `search`, `fetch`, `page`, and `capture` tools plus a `dex-query` prompt over MCP, tagging every result with its source instance.
- `dex-connect` merges a `dex` server entry into the desktop app's config in one command, launched through an anchor instance's own `bin/dex` so its engine pin stays the version authority.
- Sync now notices when a machine's desktop app has no dex connected (or is missing one instance) and adds a "Chat connection" line to the report, prompting the session to offer the setup.
- `docs/connect.md` walks a session through the whole connection setup end to end, and `docs/start.md` now offers it as Step 7 of onboarding a new instance.
- Backfill guidance for pulling a Discord export via DiscordChatExporter, including token handling and channel discovery.

🔧 Changed
- Corpus, wiki, inbox, and taxonomy paths on `Instance` are now named properties (`inbox_dir`, `wiki_dir`, `taxonomy_path`) instead of ad hoc path joins.
- The bundled instance template is now resolved through one shared `template.py` helper instead of being duplicated across `sync.py` and `new.py`.

## [0.1.9] - 2026-08-30

✨ Added
- Undescribed media are now tracked: any item carrying more media files (or attached markdown/documents) than written descriptions shows up on the run report, `enrich status`, and the health check under a new "Describe these" queue until the descriptions are written.
- Backfill attachments are now materialized into `media/` automatically — a migration copies existing exports' local attachments out of `raw/` so they finally enter extraction, digests, and the describe queue instead of being silently invisible to the pipeline.
- Parked units waiting on a capability with no mechanical provider (the "cognitive floor") are now distinguished from ones genuinely waiting on an active provider, both in the ledger and on the run/status reports — captioned "no provider will appear — you read this one" instead of a misleading retry note.

🔧 Changed
- `raw/` exports are now tracked by Git LFS wholesale instead of by a fixed extension list, so exporter-named assets with unusual or missing extensions no longer slip past LFS tracking.

## [0.1.8] - 2026-08-28

🔧 Changed
- The closing report to the owner at the end of a run is now composed with judgment rather than rendered from a fixed surface — its required content is still fixed, but its shape adapts to what happened.
- Item receipts render through the surface as before in attended sessions, but in scheduled runs they now stay in the transcript and are summarized in the closing report instead of being emitted verbatim.

## [0.1.7] - 2026-08-28

✨ Added
- A parked run that waits on transcription now re-queues and drains in the same run instead of needing a second run — a media reel goes from fetch to transcript in one pass when a provider is active.
- The status report marks a waiting item as drainable when its provider is active, instead of wrongly telling you it's waiting for one to appear.

🔧 Changed
- `enrich pass` now rejects an item id that doesn't match a live corpus item, catching accidental multi-line pastes of ids that used to silently record as one unclaimed, unresolvable entry.
- A rerun that returns a much smaller body (e.g. a paywall or login stub) now keeps the previously stored content instead of overwriting it with the stub.
- Dropping a unit's superseded output file on re-landing now matches any file recording the same URL, not just files following the old naming pattern — so hand-renamed files get cleaned up too.

🐛 Fixed
- Migration added to remove leftover duplicate output files that a past defect left behind, once per affected item.
- Migration added to split old pasted-list pass records into correct per-item records.
- Migration added to restore article bodies that were previously overwritten by a truncated wayback-archive rescue, using the instance's own git history.

## [0.1.6] - 2026-08-27

✨ Added
- Extraction lifts a page's declared description (`og:description` or `description` meta) into the frontmatter — recovers standfirsts/decks that trafilatura drops as header boilerplate, like Substack's post-header sentence.
- Downloaded media is byte-sniffed and named by what it actually is, not the URL's extension — catches CDNs that content-negotiate a different format than the URL claims (JPEG served from a `.png` URL, AVIF/HEIC/HEIF/MP4/MOV containers, WebM vs MKV, SVG).
- A media URL that answers with an HTML/XML/JSON page instead of real media bytes is now blocked (and escalates to manual after repeated attempts) instead of silently saving the page as an image file.
- `dex-lint` gained a `media:` drift advisory — flags a digest whose stated media paths no longer match what's actually on disk, in either direction, without failing the check.
- Digests now list every media file an item carries, including files the media stage downloaded into `enrichment/<id>/` that never made it into the item's own frontmatter.

🐛 Fixed
- A heading's permalink icon rendered as a visible glyph character (`#`, `¶`, `§`) no longer swallows the whole heading or leaks the glyph into the heading text.
- A redownloaded media file that changes format between runs (e.g. a CDN switching from JPEG to PNG) now replaces the old file in its slot instead of leaving both on disk, double-spending the per-item media cap.
- An interrupted download's leftover temp file is no longer miscounted as a real media file against the per-item cap, and gets swept up when its slot is next written.

## [0.1.5] - 2026-08-27

✨ Added
- New Instagram driver — share a post link and get its caption, author, date and media, read without needing an account; videos are transcribed, images kept beside the caption, and private posts park with a note to screenshot instead.
- `instagram_base_url` config key to point at an alternate media proxy if the default host goes down.

🔧 Changed
- Media downloads that come back empty now retry instead of being recorded as done with a blank file.
- Provider errors on Instagram parks (e.g. no speech detected) now say the caption is already stored, so it can be kept as the record instead of chased as a failure.
- A dead media-proxy URL for an Instagram post now asks for a requeue or a different proxy host, rather than being treated as permanently gone.

## [0.1.4] - 2026-08-27

🐛 Fixed
- A `<br>` between two parts of an HTML heading (e.g. a title and its subtitle) now becomes a space instead of being dropped, so the parts no longer get welded into one run-together word.

## [0.1.3] - 2026-08-27

🔧 Changed
- Removed CI as a separate workflow — the four gates (tests, ruff, ty, format) now run only locally and at release time, not on every push or PR.

## [0.1.2] - 2026-08-26

🔧 Changed
- CI now runs on pushes to every branch, not just pull requests.
- The release tag build now bumps `pyproject.toml` and `uv.lock` to the release version before building the wheel, keeping the tag's lockfile in sync with its version.

## [0.1.1] - 2026-08-26

✨ Added

- `DEX_ISSUE_REPO` environment variable — point crash/issue filing at a scratch tracker instead of the shared public one, useful while testing the engine itself.
- Run reports now surface an "Already stored" section when a re-fetch matches what's already on disk, so a run no longer says "nothing to report" right above a count of units it just processed.

🔧 Changed

- X posts with a long-form article now render the article's full body (headings, lists, quotes) instead of just the announcement text, which previously stored only a link and threw the article away.
- Sharing an X article URL directly now parks with guidance to capture the original post instead, since the article can't be fetched on its own.
- Web page extraction now repairs known markup traps before parsing — empty permalink anchors that were swallowing heading text and code blocks, and line-break-padded headings — and automatically keeps a discussion thread's comments when they clearly are the content, rather than always stripping comments.

🐛 Fixed

- Crash-report scrubbing now also catches URLs with the scheme stripped off and bare item-id slugs, closing two ways private addresses or item identifiers could leak into a filed issue.
- A ledger migration requeues X posts that were previously stored as a bare article link so their real content gets re-fetched.

## [0.1.0] - 2026-08-25

✨ Added

- Driver-based ingestion for web pages, X posts, YouTube, GitHub, arXiv papers, podcasts, and documents — each source is fetched by the driver that understands its shape.
- Transcription, document extraction, and OCR as pluggable capabilities — audio gains transcripts, and PDF/Word/PowerPoint files become readable markdown.
- Link harvesting via `bin/dex enrich fetch` — a session promotes the links worth following from a fetched page, bounded by depth and a per-item URL budget.
- Media capture — a page's lead images and a post's attachments download beside its text, LFS-tracked whatever the extension.
- Engine-defect reporting via `bin/dex issue` and an automatic crash filer — issues reach the public tracker with nothing private in the payload.
- Rendered report surfaces via `bin/dex render` — run reports, status, receipts, and health checks are consistent markdown, never hand-drawn.
- Verb-written state throughout — digests, heals, stage passes, exclusions, and compaction each have a command, so a malformed record is impossible.
- Health checks with judgment repairs — lint names every finding with its repair, and sessions reconcile counts against the work they just did.
- Tag-pinned releases — `bin/dex sync` bumps an instance's pin, refreshes machinery, and runs migrations in one motion.
- Three migrations that carry a v0.0.1 instance to this engine losslessly — rehearsed on faithful copies of five real instances before tagging.
- `dex-new` instance scaffolding and a single getting-started guide covering dependencies, create-or-join, and scheduling.
- Phone-shortcut capture of images, PDFs, and media alongside links and text.
- CI across Python 3.11-3.13 on Linux and macOS, a daily third-party drift watch, and a pre-tag release gate.

🔧 Changed

- Source kinds are renamed — tweets are `x` and blogs are `web`, with existing state and files migrated automatically.
- `normalize-config.json` becomes `state/config.json` — unknown keys are rejected loudly instead of ignored.
- X, YouTube, and arXiv links collapse to one canonical identity per work, so duplicate spellings no longer fetch twice.
- Run reports name every item owing work and the exact command that heals anything parked.

🗑️ Removed

- The `dex-ingest` skill is retired — capture and run each own their half of it.
- The never-applied `name_map` config key is gone.

🐛 Fixed

- A site blocking the fetcher now parks as `blocked` and retries with backoff instead of being marked dead forever.

## [0.0.1] - 2026-08-18

Initial release.
