# dex-engine — the shared engine behind every dex instance

Public repo (github.com/leeovery/dex). It contains machinery only — never
personal data, tokens, or instance content, and no knowledge of any specific
instance: instances are private content repos that run this machinery, and
the engine stays unaware of which ones exist.

## Structure

- `src/dex_engine/` — the mechanical commands, exposed as entry points in
  `pyproject.toml` (`dex-normalize`, `dex-enrich`, `dex-lint`, `dex-map`,
  `dex-exclude`, `dex-inbox`, `dex-sync`, `dex-directive`, `dex-render`,
  `dex-new`, `dex-issue`, `dex-serve`, `dex-connect`, `dex-run`) and run in
  instances
  through the `bin/dex` shim (`uvx --python 3.14 --from` this repo at the
  pinned tag; `serve --launchd` alone execs the `dex-serve` of the
  environment uvx resolves for that release, because launchd hands a job
  its socket only in the process it started and uvx runs its command as a
  child):
  - `pipeline/` — the ledger-driven core: `types.py` (enums, dataclasses,
    Instance/Config), `ledger.py` (the one serialization boundary),
    `detect.py`, `registry.py` (explicit ordered driver list), `run.py`
    (the orchestrator; the pipeline's single broad except), `classify.py`
    (central failure classification + the scrubber), `transcribe.py`,
    `enrichment.py` (the one enrichment-file format point), `urls.py`,
    `ownership.py` (which live item claims a work unit), `capture.py`
    (`enrich item new`), `digest.py` (`enrich item digest` — the ONE
    digest write point), `describe.py` (`enrich item describe` — the ONE
    media-description write point), `placement.py` (`enrich place` — the
    ONE taxonomy/entity-members write point), `issues.py` (the issue
    filer), `observed.py` (`dex issue` — the observation-shaped
    producer and its leak rejectors), `results.py` (what a run, a
    transcription drain and the status view found, as data beside the
    report each rendered).
  - `run/` — `dex-run`: the code's part of a run, in one pass that ends
    with nothing left or the jobs a session does: `run_pass.py` (the pass:
    every step in order, each able to end it with a job; its one broad
    except), `jobs.py` (the kinds of job, and what each is read off),
    `listing.py` (everything the instance owes: a job, or a named wait),
    `writeup.py` (which steps of an item's write-up are still to do),
    `handover.py` (what became of the jobs a session was handed: closed,
    left as looked at, tried again or set aside), `unfinished.py` (files
    a job nobody could finish, by its kind alone),
    `branch.py` (whether the checkout is one a run may work in),
    `state.py` (the state files that will not read, and why), `tree.py`
    (what is uncommitted, and what changed between two looks), `health.py`
    (when the health check is due), `git.py` (the ONE place the engine
    commits, merges and pushes for a run), `lock.py` (one pass at a time
    in an instance), `memory.py` (`cache/run.json`, what one run leaves
    for the next), and `cli.py` (`dex-run`, `--check`, and `--done`, which
    commits and checks a session's work before the next pass).
  - `drivers/` — one per source shape: youtube, x, instagram, github,
    paper, podcast, web (catch-all, always last), file; `transport.py` is
    the HTTP seam.
  - `capabilities/` — transcribe (whisper-local floor, whisper-api, and
    `speech.py`, the voice detection a post's video meets before either
    hears it), extract (anydoc, csv-builtin, cognitive floor), ocr
    (cognitive floor).
  - `render/` — `kernel.py` (markdown composition primitives),
    `surfaces.py` (named report surfaces), `cli.py` (`dex-render`).
    Judgment decides, code renders. `design/ingestion-pipeline.md` §11
    records where the surface vocabulary and layout rules came from;
    `surfaces.py` is what they are now.
  - `serve/` — the MCP server (`dex-serve`): `roster.py` (which instances
    one process serves, and the `<instance>/<item-id>` namespace),
    `library.py` (the reads: search, fetch, page, and the map reads
    topics/entities/graph off `state/map.json`, each answer or refusal
    noting any instance it drew on whose pin names another release), `steering.py` (the
    words: instructions, footers, the dex-query prompt read from the
    bundled skill), `server.py` (the tool and resource wiring), `cli.py`
    (the server speaks stdio to the client that started it or, launched
    by launchd, streamable HTTP on loopback to every Claude Code session),
    `http.py` (that launchd mode: stateless HTTP on the loopback socket
    launchd holds, exiting once nothing has been open for 15 minutes or
    once the anchor's pin moves),
    `launchd.py` (the one place that knows the launchd job behind that
    shared server: its plist, loading and unloading it, putting back the
    job a failed install replaced, the answer check, and reading back what
    it serves), and `connect.py` (`dex-connect` —
    the one write into a chat client's own config, for every client on
    the machine: the desktop app's file merged in process, Claude Code's
    through `claude mcp` — on macOS the shared server's URL, written once
    its job is loaded and the server has answered, elsewhere the stdio
    command — every server launching through an anchor instance's shim so
    no second version pin exists; and the switch sync runs, which moves a
    Mac whose Claude Code still runs the stdio launcher onto the shared
    server the same way, never raises, and keeps a moved machine's job
    loaded). Hands, not an agent — it never calls a
    model and never judges relevance; the calling model does the
    searching.
  - `migrations/` — numbered state migrations, run by sync before anything
    touches state.
  - `directives/` — numbered directives: judgment work on an instance's
    own files that a migration may not do. Each is `directive_<n>.py`
    (its intent, a check that names every unmet condition, optional
    materials: text rendered for the instance, which `dex-directive show`
    prints between marker lines, and `show <n> --materials` alone, byte
    for byte, and optional `PERMITS`: the `dex-enrich` verbs its own work
    runs) with its instructions beside it as `directive_<n>.md`. The run
    hands the pending ones over after its pull, one at a time, the session
    performs each, `dex-directive done` records each in `state/directives.jsonl` only
    once its check passes, and `dex-new` records every shipped one as
    done. While any is pending, `dex-inbox`, `dex-normalize`, `dex-enrich`
    and `dex-exclude` refuse through the package's one gate,
    `refuse_while_pending`, called from each CLI's `main`, save a
    `dex-enrich` verb every pending directive permits, and `place` and
    `item digest` while a merge is in progress, because the pull comes
    before the directives and they alone settle a conflict in the files
    they write. A directive never
    asks a session to delete a tracked file: an unattended session's
    permissions refuse it, and a directive that cannot complete is
    retried every run while content waits. The procedure
    lives in the commands' output, never in the synced skills: `list`
    says how to perform the pending ones, and `done`, refusing an unmet
    check, says what the session does next, so a session holding instructions
    older than the engine it just synced still does it right. A directive
    always completes unattended and never waits on the owner, so one that
    did not is filed as an engine defect whatever stopped it, a refused
    permission included. Directive 1
    rehomes an owner-written CLAUDE.md, which its code finds in git
    history and prints in its materials beside the server and channel
    ids read from the head of each Discord export (scope into `lens.md`,
    Discord facts into config; with no stated scope to carry, it writes
    no `lens.md`, and the instance is a general knowledge dex). Its
    instructions claim authority over config in their own text, because
    the first run after the release still holds the previous release's
    instructions, which forbid editing config unattended. Directive 2
    rewrites the README from the template. Directive 3 repairs what
    0.2.2's heal re-reads and x-post transcripts left: its materials,
    read from the ledger and git history at the commit before migration
    15 was recorded, list each changed page with what it lost, each
    transcript an unasking engine wrote, and each digest drawn while a
    video was gone; the session keeps, restores from history or merges (a
    merge leaves the copy now whole and adds the earlier copy's lost
    passages word for word under one dated section, which the check holds
    line by line), takes out what is not speech, and keeps or revises each
    digest drawn
    from what it replaced through `enrich item digest`, the one verb it
    permits, carrying forward every fact still true.
  - `pin.py` — the ONE `.dex-engine-pin` read/write point, shared by sync
    and the server's launchd mode, which watches its anchor's pin.
  - `numbered_log.py` — the ONE `{number, engine, date}` log reader and
    appender, behind `state/migrations.jsonl` and `state/directives.jsonl`.
  - `corpus.py` — the ONE corpus-item frontmatter read/write point.
  - `lens.py` — the ONE lens check (does `lens.md` state a lens: missing
    or empty is a general knowledge dex and no finding, while the seed's
    placeholder lines left or an unreadable file are a note, never a
    failure), shared by lint, sync, the server's instructions and
    directive 1's check.
  - `wikitext.py` — the ONE `[[wikilink]]` extraction (serve's page reads
    and the map compiler share it).
  - `instance_map.py` — `dex-map`: compiles `state/map.json` (topics,
    entities, typed relation graph) and renders `wiki/index.md` from the
    same compile, both deterministic to the byte, from taxonomy,
    entity-members, corpus and wiki. The index is a rendered surface —
    regenerated whole at every compile, never hand-edited, unpinnable.
  - `seeds.py` — the ONE render of the owner's two seeds, `README.md` and
    `lens.md`, for one instance: named for its directory, the README's
    lens line linking `lens.md` (always for `dex-new`, which seeds one)
    or, for an instance with none, naming a general knowledge dex, and
    its join prompt either left for setup to fill (`dex-new`) or filled
    from the `origin` remote, the whole section dropped without a GitHub
    origin (directive 2).
  - `origin.py` — the ONE reading of the `origin` remote as a GitHub
    `owner/repo` (the inbox's release checks and the README render),
    always the stored URL, never one an `insteadOf` rewrite expanded.
  - `gitread.py` — read-only git queries (`git -C <root> …`): what git
    printed, or `None` when it cannot answer; the default git seam for
    `origin.py`, directive 1 and migration 20, whose restores read a file
    as a checkout would write it (`checkout_bytes`: an LFS file as its
    content where a store holds it, else as its pointer).
  - `template.py` — the ONE place that knows where the wheel-bundled
    `instance/` tree lives (sync, `dex-new`, the server's prompt).
  - `enrich.py` · `normalize.py` · `inbox.py` · `lint.py` · `sync.py` ·
    `exclude.py` · `new.py` · `issue.py` · `directive.py` — thin argparse
    CLIs over injected Instance/Config; zero import-time state anywhere.
- `instance/` — the template for a new instance, bundled into the wheel:
  the `dex` shim, `gitattributes`, `dex-contract.md` (the shared instance
  contract, synced to `.claude/dex-contract.md`), `CLAUDE.md` (synced to
  the instance root and engine-owned, identical in every instance: it
  imports the contract alone and names no instance, and names `lens.md`
  as data the judgment steps read, never an import, because a run
  writing an imported file reads to Auto mode's safety check as a session
  rewriting its own instructions; sync leaves a
  copy that git history does not hold, because it has uncommitted changes
  or sits outside a repository, alone and says so on its report, so an
  owner's edit is overwritten only once it is recoverable), and
  `skills/` (`dex-capture`, `dex-query`, and `dex-run` + `dex-lint` each
  with their `references/` — each dir synced recursively into
  `.claude/skills/`; the `dex-` skill namespace is engine-owned and sync
  retires skills the template drops). Two seeds are written once by
  `dex-new` through `seeds.py`, each with the instance's name filled in,
  and never copied by sync, because both are the owner's: `README.md`,
  how the instance shows on GitHub, and `lens.md`, the seed lens whose
  placeholder lines the lens check reads, which an owner who wants a
  general knowledge dex deletes. An instance older than the lens reaches
  the same shape through directives 1 and 2, which render the same two
  seeds (directive 1's only when there is a scope to carry). Everything
  instance-specific lives in `lens.md` and `state/config.json`.
- `docs/` — human guides only: `start.md` (the single entry point, fetched
  raw by the getting-started prompt: dependencies, create or join, schedule,
  capture), `shortcut.md` (build the phone shortcut), `capture.md` (the
  capture protocol any client implements), and `connect.md` (fetched raw the
  same way: wire this machine's instances into the desktop app's chat).
- `.ledger/` — the design record, kept with Ledger and encrypted in git
  (see The design record, below). New design work happens here, never in a
  new `design/` or `backlog/` file.
- `design/` — the designs written before the record, one markdown file
  each. Once work reaches a design's area, the design moves to
  `.ledger/specs/built/`. **A design file is a locked snapshot, not a
  living document.** It records what was
  decided and why, at the moment it was decided; it is not a claim about
  how the system works today. The code moves on, and so do the owner's
  views. Read one to understand why something is the way it is — never as
  the authority on what is currently true. That authority is the code, this
  file, and the docs. Updating a shipped design is allowed but unusual, and
  never the default reflex.
- `backlog/` — the ideas filed before the record, one file each, indexed in
  `backlog/index.md`. When one is picked up, it moves into the record and its
  file and index line are deleted; a new idea goes into the record as an
  open question, never into a new file here.
- `field-notes.md` — hard-earned, device-verified facts about the platforms
  dex builds on (Shortcuts, GitHub tokens, scheduled-task hosts, cowork).
  Agent-facing, never owner-facing. Check it before building on any of
  those surfaces; append what you verify the hard way.
- `.github/workflows/` — `live.yml` alone, the daily third-party drift
  watch, the engine's own dependencies included. The gates run on your
  machine and at the release tag, never in Actions. See Development below.
- `example/` — a toy instance showing the shapes.

## Design (current, in force)

- **One capture method.** Every capture is one `.md` in the instance's
  `inbox/`; the note lives in the file body. Binaries stage as assets on a
  standing `inbox` release and `dex-inbox` materializes them into
  `media/<id>/` where LFS applies, deleting the asset. Git history stays
  text-only. In-session captures go through the dex-capture skill — same
  file, committed directly. Protocol: `docs/capture.md`.
- **Mechanical vs cognitive.** Engine commands fetch, move, and verify
  deterministically; the ledger is the work queue and `dex-run`'s report is
  the session's work list, which `dex-run --done` commits, checks and renews
  until nothing is left, or nothing on the list had changed. A job is worked out from the state on disk at every
  pass, so what a dead session left is listed again; `cache/run.json` holds
  only what no file says, such as which steps of a write-up were seen
  missing and how often a job was tried, and a machine may lose it.
  Understanding — describing media, digesting, placing, writing wiki pages —
  is Claude's job, specified in the synced skills. State-bearing reports render through surfaces, never
  hand-drawn; the one hand-composed report is a session's closing
  summary to the owner — free-form by design, its required content
  fixed by the dex-run skill.
- **Digest classification is a moment; taxonomy placement is current.** A
  digest's `topics:`/`entities:` frontmatter records the classification made
  at digest time, in the vocabulary available then — candidate names
  allowed — and is never rewritten when the taxonomy changes; the only
  legitimate rewrite is re-running the digest verb because the item was
  re-read. The staleness is load-bearing, not drift: topic sweeps and
  splits find members by reading digests for names finer-grained than the
  current taxonomy, and taxonomy is rebuildable from digests only because
  classification lives there. `state/taxonomy.json` alone says where an
  item is filed today, so the two files disagreeing is expected. Treat
  that frontmatter as pipeline plumbing: never present it to a human or an
  answering agent as an item's current topics.
- **Judgment files have verb custody; derived files are compiled.** Every
  state file a session once hand-wrote now lands through a verb — digests
  via `enrich item digest`, taxonomy and entity members via `enrich
  place` — the session supplies the values, the engine owns the bytes.
  What derives from them — `state/map.json` and `wiki/index.md` — is
  compiled by `dex-map`, triggered by the writing verbs and by every
  pass of `dex-run`, and deterministic to the byte, so lint's freshness
  check is a recompile and a diff. Nothing derived is ever hand-edited,
  and the index is unpinnable: a catalog correction is a taxonomy
  correction, made through the verb.
- **No server-side machinery in an instance.** An instance runs no Actions and
  no webhooks: the contents-API PUT is the commit, and failures surface in
  sessions where someone can act. This is a rule about the *data* path — no
  robot writes to a knowledge base. The engine repo is a code repo and does run
  one Action, the drift watch (below); nothing in it touches an instance.
- **Auth is borrowed, never stored.** Commands resolve GITHUB_TOKEN, then
  `gh auth token`. Declared instance dependencies: git, git-lfs, uv, gh
  (authed). The only stored credential in the whole system is the PAT inside
  the phone shortcut.
- **Engine/instance separation.** Instances hold content plus synced
  machinery; every machinery change happens here and reaches instances via
  `bin/dex sync` (pinned: `.dex-engine-pin` is one line, `<tag> <commit>`;
  Mint cuts releases, sync bumps pins, runs migrations, reads which
  directives are pending, and on a Mac whose Claude Code someone
  connected moves it onto the shared dex server by itself once the anchor
  runs the release, filing any failure as an engine issue, leaving the
  working entry in place and waiting a day before the same release tries
  again). A run
  loads its instructions before it syncs, so when the sync writes or
  removes CLAUDE.md, the contract or a skill, `dex-run`'s report opens with
  the files to read again and the run goes on under them. `dex-sync` run
  by itself closes its report with a line ending the run in progress, and
  the next run carries on under the new instructions: that is what ends a
  run started by instructions older than `dex-run`, and the line lives only
  in the sync-report surface, because the report is the one text from the
  new release such a run reads. The shim reads
  the pin beside itself, never from the working directory, and launches by
  the commit: uv never re-resolves a full commit, so a launch skips the
  release lookup a tag costs every time. Nothing is ever fixed by
  hand-editing a synced file in an instance.
- **The engine stays Python, and offline is a non-goal.** A Go or Rust
  rewrite was considered on 2026-08-21 and rejected: the dependencies are
  the engine — yt-dlp, faster-whisper, trafilatura, the document extractor
  — and a rewrite would shell out to most of them while losing the rest.
  Running with no network was ruled a non-goal on 2026-09-16: the sessions
  that drive an instance need the network anyway, so nothing here is built
  or argued for the offline case.

## Development

**The gates.** Four commands, run in two places and nowhere else — on your
machine as you work, and in front of the release tag:

```
uv run pytest -m "not live" -n 6 --dist worksteal   # the default suite
uv run ruff check
uv run ty check
uv run ruff format --check .
```

**The suite runs six tests at a time.** The run command's tests drive real
git, about a second each, and one after another the suite takes most of half
an hour. `--dist worksteal` keeps the last worker from being left with all
the slow ones. Both are on the command and not in pyproject's addopts,
because mutmut runs pytest in its own process, where workers would hide the
mutant. A test therefore never shares a port, a launchd label or a path
outside its `tmp_path` with another.

**Formatting gates because the tree is format-clean.** `ruff format` reaches
only shipped code: pyproject's `extend-exclude` keeps it away from markdown
(the design doc's aligned protocol sketches are prose, not code, and the
installed skills are markdown). Within that boundary every file satisfies the formatter,
and the check exists to keep it that way — format what you touch, and never
reformat files you are not otherwise editing.

**The shim is tested under four shells.** "POSIX sh" is not one interpreter —
macOS's `/bin/sh` is bash in POSIX mode, a Linux instance's is dash — so
`tests/test_shim.py` parametrizes every case over `sh`, `bash`, `dash` and
`ksh`, skipping any the machine lacks — silently, and still reporting green.
No workflow forces them any more, so the only defence is local: `brew install
dash ksh` if you touch `instance/dex`, and set `DEX_SHIM_SHELLS="sh bash dash
ksh"` to turn a missing interpreter into a failure instead of a skip.
Bashisms in that file are invisible under macOS's bash-backed `/bin/sh` and
fatal in an instance, and nothing downstream will catch one.

**Live checks** (`.github/workflows/live.yml`, daily plus manual dispatch,
never a gate). Third parties drift on their own clock, which has nothing to do
with release timing, and the workflow watches them in three jobs. Two split
`pytest -m live` between the checks a datacenter IP can be trusted with (arXiv, the iTunes
lookup, the eight GitHub contents/matching-refs checks through an authenticated
`gh`, the Wikipedia page-audio extraction) fail the run and mail the
maintainer, which is
GitHub's own default for a failed scheduled workflow and needs no robot in the
issue tracker. Everything marked `ci_hostile` — fxtwitter, the two YouTube
root-namespace checks, wayback, instagram.com's bot-UA `og:` fetch and the
three embed-proxy probes, the two whisper HuggingFace fetches (the ~75MB
model, the ~2.4MB tokenizer) — runs in a `continue-on-error` job that never
notifies, because those endpoints answer a runner differently from a laptop
and a false alarm every morning trains you to ignore the real one. Read that
job when a driver misbehaves in the field.

The third watches the engine's own dependencies drift. Instances launch
through `uvx`, which never reads `uv.lock`: whenever it builds a tool
environment (a new pin, a cleared cache) it resolves every dependency to the
newest release `pyproject.toml` allows, so the gates, run against the lock,
can stay green while instances run something else. PyAV 19 removed an
argument faster-whisper passes, and instances broke on it for a week while
the suite ran 18. `fresh dependencies` runs `uv lock --upgrade`, its log
naming each package that moved, then the default suite on macOS, as a
cold-cache instance would, and fails the run and mails the maintainer like the
trusted checks. It upgrades the test tooling too, so read which package
moved: a runtime dependency is pinned out with a ceiling in `pyproject.toml`
(never only in the lock, which instances do not read) or adapted to; a test
tool is the lock's and the suite's business.

`live.yml` pins `actions/checkout` to its major, which moves on its own.
`astral-sh/setup-uv` cannot be: astral-sh publishes bare-major tags only up to
`v7`, so `@v10` does not resolve and the pin is an exact release. It needs
bumping by hand, and nothing will tell you — check it when a runner image
deprecation bites, or once a year.

One trap: GitHub disables a scheduled workflow after 60 days without a commit
to the repo, and only emails to say so. A quiet quarter therefore stops the
drift watch silently — re-enable it from the Actions tab, or fire it once by
hand with `workflow_dispatch`.

**The release gate** (`.mint.toml`, `[release.hooks] preflight`). The four
gates run before Mint does anything else — before the AI notes, before the
review, and long before the tag. A failure aborts with no bookkeeping commit
and no tag, which is the point: instances pin tags, so a broken tag reaches
every instance at its next sync and the only rollback is hand-editing pins.
`pre_tag` bumps pyproject and uv.lock together to the release version
(`uv version "$MINT_NEW_VERSION"` — mint's hooks run on the pre-bump tree, so
left to mint the bump lands a pyproject that disagrees with the lock, which is
how the v0.1.1 tag failed every `uv sync --locked`), then builds the wheel at
that same version. The live suite stays out, and so does
mutation testing — hours, not seconds. The mutation audit belongs to the
FEATURE, not the release: releasing is the owner's act, so an audit
deferred to "before the tag" is an audit nobody runs. Finishing any work
that touched pipeline logic includes auditing the modules it changed with
`./mutate` (below) and reading the survivors — a feature is not complete,
and not reported complete, until that has happened.

**Mutation testing** (`mutmut`, in the `mutation` dependency group; `./mutate`
at the repo root is its entry point). Not an automatic gate, not in any
workflow: a whole-repo run against 1800 tests takes hours and buries the
answer. It is an
audit you point at ONE module you suspect, and the closing step of any
feature that touched pipeline logic —

```
./mutate run "dex_engine.pipeline.classify.*"
./mutate results | grep -v "not checked"
./mutate show dex_engine.pipeline.classify.x_classify_http__mutmut_2
```

`./mutate run` forks four workers at `nice` 10 (`DEX_MUTATE_CHILDREN` sets
the count): mutmut's own default is one per core, and every run first traces
the whole suite, so two audits at once, or one beside the suite, starve the
machine. Run one audit at a time.

A module takes a minute or two. Reading the result is the part that matters:

- `killed` (🎉) — a test failed when the line changed. That is the claim the
  test makes, verified.
- `survived` — every test still passed with the code altered. Look at the diff
  before believing it. A survivor that flips a boundary (`< 300` → `<= 300`)
  or drops a branch is a real hole: some test asserts it covers that line and
  does not. A survivor that rewrites a `reason` string or a log message is an
  **equivalent mutant** — the behaviour under contract did not change, and
  writing a test to kill it would only pin prose. Not every survivor is a bug;
  the tool finds candidates, you decide.
- `timeout` — the mutant looped forever. Counts as killed.

One collection trap, hit in the field: a module-glob run can silently omit a
function — its mutants are generated under `mutants/` but never scheduled, and
`./mutate results` shows no row for them, which reads as a clean audit. And
the results listing drops fully-killed functions too, so absence there proves
nothing either way: verify scheduling by grepping the generated `mutants/`
tree for each function you touched, and force a missing one by explicit name
(`./mutate run "dex_engine.normalize.x__copy_once__mutmut_*"`).

Start every audit with `rm -rf mutants`: a tree left over from a previous run
lies after a rename — mutants of the renamed function all report "survived"
without any test executing, including obviously fatal ones.

A second trap, also hit in the field: mutmut skips every DECORATED class
outright, so the methods of a `@dataclass` (`_Drain` is one) generate no
mutants at all — no rows, nothing to schedule, and an explicit run against
one aborts with "nothing matches". An audit of such a method is hand work:
apply the operator with an edit, run the suite, revert.

`mutants/` is a scratch copy of the tree; it is gitignored and safe to delete.
Three accommodations make a run possible at all, and each is commented where
they live: three tests are deselected in `[tool.mutmut]`, because mutmut
instruments by renaming functions and writing mutant copies beside them, and
those three assert on a traceback frame's function name
(`tests/pipeline/test_issues.py`) or count a call in the module's source text
(`tests/pipeline/test_ledger.py`); and `tests/conftest.py` relaxes one
hypothesis health check when `MUTANT_UNDER_TEST` is in the environment,
because mutmut calls every property twice in one process and hypothesis reads
that as two executors. A third keeps one method out of mutation altogether:
`serve/http.py`'s `Activity.__call__` carries `# pragma: no mutate block`,
because uvicorn tells an app from an app factory by calling it with no
arguments, mutmut's trampoline accepts any, and every served test then fails
before a mutant runs; audit that method by hand. None weakens an ordinary run.

## Releasing with mint

This repo releases with mint: `./release` runs `mint release` with the
flags you pass. Run `mint agent release` before releasing or suggesting a
release, and `mint agent` for mint's other guides.

The person releases this repo. When changes worth releasing have
landed, say so and hand over the release command. Release only when the
person asks you to.

## When you change things (anti-drift rules)

- **Design happens in the record.** An idea is discussed properly with the
  owner, and what settles is recorded through `ledger add`: decisions,
  findings and open questions, with a spec in `.ledger/specs/` where the
  build needs one. A backlog idea picked up moves into the record, and its
  file and index line are deleted. The backlog is neither a design surface
  nor a work log.
- **A shipped design describes its moment, not the present.**
  `design/ingestion-pipeline.md` is the largest and most recent, and it is
  still a snapshot: it is why the pipeline is shaped as it is, not proof
  that any given line still holds. Where it disagrees with the code, the
  code wins and the doc is stale. Where it disagrees with what the owner
  now wants, the owner wins. Consult designs for reasoning and prior
  argument; verify current behaviour by reading the code or running it.
- **Comments earn their place — and never reference the design doc.** A
  comment or docstring exists only for what the code cannot say: a
  non-obvious constraint, a deliberate surprise, a wild-data fact, a why.
  No narration, no restating the line below, no traceability breadcrumbs
  ("§14", "phase-3 review", "per the design"). When a constraint from the
  design matters at a call site, inline it in full, self-contained — the
  design doc never ships to instances, so a pointer to it is broken on
  arrival, and even in-repo it rots. This file, the backlog and the record
  are the only places that may name a design doc.
- **Commands** (add / rename / change behavior): update the `pyproject.toml`
  entry points, the `instance/dex` usage line, the README command table, and
  `KNOWN_VERBS` in `pipeline/observed.py` together — a test pins that tuple
  to pyproject's scripts, so the fourth place fails loudly if forgotten.
- **The run's flow, or a kind of job**: `src/dex_engine/run/`, the
  `run-report` surface, `instance/skills/dex-run/` (SKILL.md + `gates.md`,
  whose headings are the surface's own, and `ingest-item.md`),
  `instance/skills/dex-lint/` and the contract's run entry describe one
  design — change them together. A quiet run reads SKILL.md and nothing
  else, so what only a job needs goes in the reference its section names.
- **Capture format or flow**: `docs/capture.md`, `docs/shortcut.md`,
  `instance/skills/dex-capture/`, `instance/skills/dex-run/` (SKILL.md +
  references), and `src/dex_engine/inbox.py` describe one design — change
  them together.
- **Corpus or state file shapes**: `instance/skills/dex-run/references/`
  (`schema.md`, `state-formats.md`) is the contract; change it in the same
  commit as the code and skills that read those files — and ship a
  migration when existing state must move, or a directive when moving it
  takes judgment a migration is not allowed to exercise.
- **Fix forward; leave stored content alone by default.** An engine fix
  changes what lands from then on, and content already stored stays as it
  is, even where the fix would read it better. Instances are other people's
  data, which nobody here can inspect, so a release that rewrites, deletes
  or re-queues stored content across every instance is the riskiest thing
  the engine ships: 0.2.2's healing migrations queued well over a thousand
  re-fetches from the live web on a large instance to redo stored pages with
  the fixed code, degraded some, deleted videos, and took a release to stop. Before anything touches existing
  instance content, stop: run it on a clone of a real instance, read what it
  actually changes, and weigh that against a mistake in an instance you
  will never see. A mass re-queue is almost never worth it. Heal only
  damage a release really did, and from the instance's own git history (a
  restore, never a re-fetch): by a migration only where it can prove
  exactly what was damaged, otherwise by a directive, which hands the
  judgment to the instance's own session. The owner's own instances heal
  through the same mechanism, never by hand first, so every instance gets
  the repair that was tested. A default, not a hard rule — but the burden
  of proof is on touching stored content.
- **Extraction changes are proven on real pages.** A change to
  `drivers/article.py` or what feeds it changes every page stored from
  then on, and unit fixtures have never caught its losses: before merging,
  run the release and the change on the same fetched bytes for hundreds of
  real pages, compare what each would store (words, links, fences, table
  rows, headings), and read every page that loses anything. The
  maintainer's checkout keeps the fetched pages and the scripts in
  `extraction-harness/` (gitignored; its README says how to run it).
- **Anything under `instance/`**: after pushing and releasing, run
  `bin/dex sync` in every instance you maintain and commit there.
- **The gates move together**: the four commands in Development are named in
  two places — `.mint.toml`'s `preflight` and the Development section itself.
  Change one and change both, or the release stops agreeing with this file
  about what "green" means.
- **A new live check picks a side**: mark it `ci_hostile` (with the reason in a
  comment on the class) if a datacenter IP would be answered differently, or
  leave it unmarked and accept that a failure mails the maintainer at 06:17
  UTC. There is no third option, and an unmarked flaky check is how a daily
  alarm becomes background noise.
- **Adding a dependency**: re-lock in the same commit (`uv lock`) — CI syncs
  with `--locked` and the release gate does too, so a stale lock fails both.
- **Decisions**: record in the design record with `ledger add`, the day
  they settle. Design files and specs are dated snapshots; this file and the
  docs are the present tense, and describe what IS, not what was.
- **README**: its under-the-hood section mirrors the structure and design
  above — keep it true whenever any of this changes.
- **`docs/shortcut.md` is device-verified**: never guess iOS Shortcuts UI —
  verify on a device or ask the owner what their screen shows.

## When you review

- **Verify by running the code, not by reading it.** Build a scratch instance
  and drive the verbs. Every finding states the trigger that reaches it and
  says whether it was reproduced or only reasoned about. Reading a line and
  imagining a path to it produces findings that cost more to triage than they
  are worth.
- **Findings are fix-or-drop.** A finding is an issue when something that
  actually happens can trigger it: a jumped clock, an interrupted run, an
  LLM-authored input file, a malformed file, a weird URL. It is not an issue
  when it needs a hand-edit of a file the contract forbids hand-editing, or a
  writer that does not exist — drop it, and don't record it. There is no
  backlog tier for review findings: a finding is fixed now or dropped, and
  `backlog/` holds only work not yet picked up — future features and
  standalone fixes, never a deferred finding.
- **Stop when a cycle returns nothing above that bar.** Early cycles on new
  work legitimately surface majors, and they get fixed. Later cycles surface a
  long tail that costs more to chase than to ship. Say the surface is done and
  stop reviewing it.
- **Decide the cheap ones.** A low-likelihood finding with a one-line fix is
  not a decision to escalate. Make the call, do it, and say what you decided.

## The design record

The design record is kept with Ledger, in `.ledger/`.

- `ledger agent` prints how to keep it; the session-start hook prints the same at each start and after each compaction.
- Only `ledger add` writes the record. Never edit `.ledger/record.jsonl`.

## Tasks in Tick

This repo keeps a task list with Tick, in `.tick/`. Before reading or changing it, run `tick agent`.

## Worktrees

- A worktree needs `uv sync` before its gates run; it builds its own `.venv`
  from uv's shared cache. Nothing else needs copying or linking.
- One full suite and one mutation audit at a time across the machine:
  implementers run only the tests of what they changed.
- Tests never load a real launchd job, write the real Claude Code config or
  reach GitHub as the owner: `tests/conftest.py` runs every test but a live
  check with `gh` signed out, so a path a test never meant to reach cannot
  file a real issue.
  A hands-on rehearsal uses a throwaway launchd label, its own loopback port
  and a scratch `CLAUDE_CONFIG_DIR`, and removes the job after.
