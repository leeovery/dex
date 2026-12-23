# Gates

The jobs that stop a run. Everything after one would build on it, so the
report lists it alone, and the run goes on once it is settled. Each section
below is headed as the report heads it. An unattended run settles all of
these itself and never stops to ask.

`bin/dex run --done` commits everything in the tree as this session's work,
files git ignores on this machine included. So commit for yourself only
where a section says to, and never run it over files you mean to leave.

**Is another session at work?** Ask this first of every file the report says
when it changed. If one that this session didn't write changed within the
last hour, another session is probably still writing it: change nothing,
commit nothing, don't run `--done`, and end the run by telling the owner
which files and why. The next run looks again. In a session the owner is in,
ask them whose the files are instead.

## Set the checkout right

A run commits to, merges and pushes the branch that is checked out, so it
works only on the one captures arrive on, which the report names, with
nothing half done. Nothing may be lost on the way there. Commit as you go,
and take the steps that apply in this order:

1. **Something half done.** `git status` says what.
   - A merge: settle its files by the conflict rules below, `git add` them
     and `git commit`.
   - A rebase: `git rebase --abort` puts back the commits it was moving, and
     the run's own pull merges them afterwards. It also throws away every
     edit made since the rebase began, so where the tree holds work that is
     nowhere else, settle the files by the conflict rules, `git add` them and
     `git rebase --continue` instead.
   - Files in conflict with neither under way: settle, add and commit them,
     finishing whatever `git status` names.
2. **The wrong branch, or none.** Commit what is uncommitted where it is, as
   **Settle what was left uncommitted** says, but making every commit
   yourself. With no branch checked out, first give the commits here a name
   with `git switch -c recovered-<yyyymmdd>`, or they belong to nothing.
   Then `git switch` to the branch captures arrive on.
3. **Bring over what belongs**: whatever is the instance's own, such as
   captures, items, digests, pages and state, that the branch you left holds
   and this one lacks. `git merge <branch>` does it, by the conflict rules
   below. Leave behind what is plainly someone's experiment. Never delete the
   branch, and name it in the closing report with what it still holds.
4. **The right branch following another name** on the origin:
   `git branch --set-upstream-to=origin/<branch>`.

## Settle what was left uncommitted

An earlier session died before it committed, or someone changed a file and
left it. Read the files with `git status` and `git diff`, and whatever else
the report says: a list that was not finished tells you what that session was
doing. A row marked as ignored by git needs `git add -f` when you commit it
yourself. Then, for each:

- **A dead run's work**: corpus items, enrichment, digests, pages, lines
  added to state files, deleted captures. It is coherent, so keep it. When it
  is all the tree holds, leave it for `--done`, which commits it as
  recovered. Otherwise commit it yourself first, as `recovered: <what>`.
  None of it is taken for finished: the next list names whatever its items
  still owe.
- **A pending directive's work** is never kept, because half a judgment is
  one nobody checked. The report names the directive, and
  `bin/dex directive show <n>` says which files are its own. Clearing it
  takes everything uncommitted with it, so look first: `git status` for the
  files changed, and `git clean -nd` for the untracked ones that would be
  deleted. Keep anything that is not the directive's by committing it, as
  this section says. Once only the directive's own files are left,
  `git reset --hard HEAD`, then `git clean -fd`. The directive is performed
  again from the start.
- **What you can't account for**, an edit of the owner's included: commit it
  yourself, exactly as it stands, as `found uncommitted: <which files>`, with
  a line in the message saying no run is known to have made it. Never tidy
  it, undo it or delete it. Name it in the closing report.

## Repair what a migration could not

Each row is something a migration skipped or found odd: the engine declined
what it could not do safely, and said so. It is said once, and `--done` takes
every row as dealt with, because code can't check, so settle each before you
run it.

Read what the row names and repair it with judgment, through the verb that
writes that file where there is one. The closing report names whatever you
could not repair. Ledger lines a migration says it dropped are not repair
work: it drops only lines that nothing on disk or in the corpus can own, and
git history holds the ledger from before.

## Resolve the pull's conflict

Two machines that both ran since they last synced can change the same file.
Resolving it is judgment, and never left for later. Resolve each file in
place, and leave the merge itself for `--done`, which commits it once no file
is in conflict. Per kind of file:

- `state/*.jsonl` and `state/exclusions.tsv` merge as a union by themselves,
  so an exclusion is never lost in a merge. If one holds conflict markers,
  the union did not run, and the resolution is still the union: keep both
  sides' lines and take the markers out.
- `state/taxonomy.json` and `state/entity-members.json` merge by judgment:
  the union of both sides' topics, entities and member lists. The verb is the
  writer, so first keep one side whole (`git checkout --ours -- <file>`).
  That is only the first half: the file has no markers left, and everything
  the other machine filed is missing from it. Read the other side (`git show
  MERGE_HEAD:<file>`) and move every definition and membership this one lacks
  in through a `bin/dex enrich place` payload. Neither file is settled until
  the other side's are in.
- `state/digests/<id>.md` is derived again, never spliced by hand: read both
  sides, write the merged judgment as the payload, and run
  `bin/dex enrich item digest --file cache/digest.json`.
- `wiki/*` is a build artifact: write each conflicted page whole from the
  merged digests and taxonomy, never around the markers. `wiki/index.md` and
  `state/map.json` are compiled, never merged: `--done` writes both once
  everything else is settled, and `bin/dex map` does in a merge you made
  yourself. The next two are not built from anything.
- `wiki/log.md` merges as a union by itself, like the state logs. If it holds
  markers, keep both sides' lines, in date order.
- `wiki/pins.md` holds the owner's corrections, which exist nowhere else: keep
  both sides'. Where the two say different things about one claim, keep the
  later one, which `git log -p -- wiki/pins.md` and the same on `MERGE_HEAD`
  date.
- A corpus file is two machines' engines deriving different `status` or
  `enrichment:` fields. The body is verbatim forever and the same on both
  sides, so keep either side's frontmatter: the next pass derives it again.
- Anything else goes the same way: understand what each side added, and merge
  by judgment.

Never leave a marker in a file.
