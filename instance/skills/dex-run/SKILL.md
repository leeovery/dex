---
name: dex-run
description: Operate this dex instance — sync, process the inbox, drain the pipeline, health-check, push. Use for schedulers (a desktop scheduled task, cron), "run the instance", "process now", or "process the inbox".
---

# Run

One command, `bin/dex run`, does all of a run that needs no judgment, and
its report lists what is left for you: the reading, the deciding and the
writing. This file is all a quiet run needs. Read a reference only when you
reach the part of the report that names it.

## Every run

1. **Run it.** Work from this instance's root, the folder holding this
   `.claude/`, and stay in it to the end; never enter another dex instance,
   even one beside this one. Before anything else touches the instance, run
   `bin/dex run` with the longest time limit you can give a command. One that
   outlasts the limit carries on in the background: wait to be told it has
   finished, and never start a second. If it says another run is already
   working here, tell the owner so and end.
2. **Read again** each file the report says sync replaced that you have
   already read, this one and the contract included, and follow it as it now
   stands. The others are read when their turn comes.
3. **Work the list** in the order given. Each section says how its jobs are
   done, or names the reference that does: read it when you get there, and do
   every job. What waits on the engine is not yours to act on. If you wrote
   anything up, answer the two questions in `references/engine-defects.md`
   before you go on, and file any defect you noticed.
4. **Run `bin/dex run --done`**, the same way. It commits everything in the
   tree, so if another session is writing a file there, let it finish first.
   It pushes your work, checks each job and prints what is left, saying what
   a job listed again still needs. If it says another run is working here,
   your work is not committed yet: wait a few minutes and run it again.
   While it lists jobs, go back to step 2, until it says to end the run. A
   job you can take no further still gets this step: leave it as it is, and
   the command counts the try and says what happens next. The one exception
   is a job whose reference tells you to end the run without `--done`.
5. **Report** to the owner, as below.

When the first report says nothing is left to do, one line to the owner ends
the run, along with whatever it holds for the owner or says went wrong.

A pass that failed is reported in its own words, loudly, once any jobs it
listed are done. Never work round a failure by hand, such as by pulling,
pushing or downloading a staged file yourself, and never leave work half done
without saying so. With the owner in the session, put the cause right with
them and run it again.

## The closing report

One report to the owner, drawn from everything this run printed and did. Its
content is fixed and its form is yours: prose where there is substance,
bullets where there is little. Cover:

- directives performed, still pending, or failed, with what the check said;
- each item written up, and each the lens verdict dropped, with its reason;
- what was parked, left or set aside, and why, and any item not written up
  because none of its sources could be read;
- what was recovered, committed as found, or repaired;
- what the health check found, when one ran;
- any engine defect filed, and any config change proposed;
- what went wrong, and everything under **For the owner**;
- the end state: pushed, committed with no origin to push to (the push is
  skipped, not passed), or nothing to commit.

One line covers everything with nothing to say. The report sums up what the
commands printed and pastes none of it, but item ids, URLs and paths are
always whole.

While there is a **Chat connection** line, close with it: one last footnote
in your own words, saying where this dex can't be reached from and offering
to connect it. On a yes, read the URL the line names and do the whole setup
yourself; the owner never runs anything.

## Unattended rules

- A scheduled run never asks the owner questions: it acts or it reports.
- **Never edit `state/config.json`**, or any other config of the owner's.
  Put the change and the reason for it in the report, for the owner to settle
  in a session with you. Two things may: a directive, over every file its
  instructions name, because it is the engine's decision and not the run's;
  and a repair job for a config that won't read, within the limits its
  reference sets.
- The lens verdict is yours to make, without asking: an item that yields
  nothing through the lens is dropped and named in the report, never skipped
  or left for someone else to decide.
- A **Lens note** is the owner's to act on: pass it on, and never edit
  `lens.md` for it.
- When the engine itself misbehaves, file it by
  `references/engine-defects.md` and carry on. A dead link, a paywall or a
  poor transcript is never filed.

## When the owner asks for more

An export to take in, or a Discord pull: `references/backfills.md`. A run
never looks in `raw/` by itself. A health check: the dex-lint skill.
