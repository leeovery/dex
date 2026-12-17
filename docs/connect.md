# Connect dex to chat

This connects the owner's dex instances to the **chat clients on this
machine**, so they can ask their own knowledge base — and save to it — without
opening a session on the instance folder. You do ALL the work; the owner never
runs commands. Report every blocker loudly and never work around a failure
silently.

There are two clients, and they are independent. The owner may want one, both,
or neither:

- **The Claude desktop app's chat** — ask a dex from any ordinary conversation.
- **Claude Code, at user level** — every Claude Code session on this machine,
  in any project, can search the owner's dexes and capture into them. Inside an
  instance folder it is redundant (the session has the real files); everywhere
  else it is the only way a session sees dex at all.

It is one command, however many clients they say yes to.

---

## Step 1: Check the ground

- **Which clients are actually here.** Ask about nothing else:

  ```bash
  command ls "$HOME/Library/Application Support/Claude/claude_desktop_config.json"
  command -v claude
  ```

  The desktop app writes its own config at first launch, so a missing file
  means it has never run — ask the owner to open it once if they want that
  client, then carry on. A missing `claude` means Claude Code is not installed
  here; do not mention that client.
- **The instances are cloned on this machine.** This connects local clients to
  local folders — an instance that exists only on GitHub cannot be served from
  here. If the owner wants one that isn't on this machine yet, set it up first
  (`docs/start.md`, the "existing" path) and come back.
- **macOS.** Only the mac location of the desktop app's config is verified. On
  anything else, ask the owner where their `claude_desktop_config.json` lives
  and pass it as `--config <path>`; if nobody knows, connect Claude Code alone
  rather than guessing at a path. Claude Code's own location needs no flag.

---

## Step 2: Find the instances

An instance root holds `bin/dex`, `corpus/` and `state/`, and carries a
`.dex-engine-pin` naming the engine release it runs. The usual home is
`~/Code/dex`, one directory per instance, so look there first and then wider:

```bash
command ls -d ~/Code/dex/*/ 2>/dev/null
command find ~ -maxdepth 4 -name .dex-engine-pin -not -path '*/.*' 2>/dev/null
```

Then **confirm the list with the owner** before writing anything. Show the
full paths and ask whether that is all of them — a dex on an external drive, a
partner's instance shared on this machine, or one they deliberately want left
out of chat. The list you agree on is exactly what gets served, and re-running
this command later with a different list is how it changes.

---

## Step 3: Ask, per client

One question per client that is present. Either can be declined, and a no
costs nothing — Step 5 tells them how to come back.

- Desktop app: "do you want to ask this dex questions, and save to it, from
  ordinary chat?"
- Claude Code: "do you want the dex server installed at user level, so every
  Claude Code session on this machine can search and capture into your dexes?"

---

## Step 4: Connect

Pick the **anchor**: the instance whose `bin/dex` the clients will run. Any of
them works, and both clients use the same one. Prefer the instance that runs
most often — its engine pin is the one the server follows, and its scheduled
run is what keeps that pin current.

From the anchor's directory, listing every instance in the agreed order and
naming only the clients the owner said yes to:

```bash
cd {anchor}
bin/dex connect --client {desktop|code} [--client {the other}] \
  --instance {anchor} --instance {other} --instance {another}
```

The anchor defaults to the first `--instance`, which is why the command runs
from that folder. To anchor somewhere else, add `--anchor {path}`. Omitting
`--client` writes every client found on this machine — pass the flags
explicitly so a declined client stays declined.

On macOS, connecting Claude Code installs **one shared dex server** for every
session on the machine, instead of each session starting its own: a launchd
job, `com.github.leeovery.dex.serve`, that holds `127.0.0.1:47811` and starts
the server through the anchor's `bin/dex` the first time a session connects.
Before it writes anything to Claude Code, the command waits for that server to
answer — up to a minute the first time, while the anchor's engine release is
built. If it never answers, nothing is written to Claude Code: on a first
connect the job is removed, and on a re-run the shared server the machine
already had is put back. Re-running with the same instances leaves a running
server alone. On any other system, Claude Code gets its own server per session,
as the desktop app does.

It prints one line per client: what it wrote, or why it skipped. Read those
lines. If it refuses outright — a path that is not an instance — read the
message out and fix the cause; it writes nothing on a refusal, so there is
no half-connected state. If one client could not be written — an unreadable
config, a shared server that would not start — it says so in a line naming
that client and exits with an error, and the other clients' lines still
print, because what they wrote stands. Fix the cause and run it again.

A Mac whose Claude Code was connected before the shared server existed moves to
it by itself, with nothing to run: once the anchor has synced to the release
that brings the shared server, its sync, or any later sync of an instance it
serves, installs the job for the same instances and anchor, waits for the
answer, and only then points Claude Code at it. If any of that fails, Claude
Code keeps the entry it had and the failure is filed as an engine issue; syncs
on the same engine release leave it alone for a day, so a server that will not
answer does not hold up every sync, and a newer release tries at once.

---

## Step 5: Make it live, and try it

- **Desktop app** — ask the owner to **quit it entirely** (⌘Q; closing the
  window is not enough) and open it again. It starts the server at launch, so
  nothing appears until it restarts.
- **Claude Code** — new sessions pick it up on their own. Any session already
  open connected its servers at start and needs restarting; `/mcp` in a fresh
  session lists `dex`. On macOS the shared server is started on demand: it
  runs while sessions are using it and stops on its own when they are done.
  To see it, `launchctl print gui/$(id -u)/com.github.leeovery.dex.serve`
  shows whether the job is loaded and whether the server is running, and the
  server's own output goes to `~/Library/Logs/dex-serve.log`.

Then have them ask a plain question — something only their dex would know,
phrased the way they'd say it out loud. If the answer cites their own
material, it is working.

---

## Step 6: Hand-Off

Tell the owner, in a few lines:

- **Ask from any chat**, in whichever clients they connected. Questions that
  touch what a dex reads for get answered from their own saved material, with
  the item ids cited. It reads the clones on this machine — nothing is
  uploaded and no key is stored.
- **"Save this to my dex"** mid-conversation drops a capture into an
  instance's inbox, exactly like the phone shortcut. It goes where they say:
  with more than one dex connected, the chat asks which one, or which ones,
  and never picks from the content. The next run reads it through that
  instance's lens; the save itself is instant.
- **The `dex-query` prompt**, in the desktop app's prompt picker, for a deep
  pull — it runs the full query procedure instead of the two or three probes a
  chat reaches for on its own.
- **Changing anything later** — adding an instance, adding a client they
  declined today, or repairing a broken entry — means asking for this same
  paste again. One path, whatever changed.

---

## If something is wrong

- **`connect` is not a command, or `--client` is not a flag.** The anchor is
  pinned to an engine release older than this feature. Run `bin/dex sync` in it
  (commit and push what it changes) and try again.
- **The desktop server never appears.** The app only spawns servers at launch:
  quit fully and reopen. If it still doesn't, check the config file — the `dex`
  entry's `command` must be a `bin/dex` that exists.
- **`/mcp` doesn't list dex in Claude Code.** The session was already open when
  it was connected; start a new one. If a fresh session still doesn't show it,
  `claude mcp get dex` says what is filed.
- **Claude Code's line says the shared dex server did not start.** Nothing was
  written to Claude Code. The line says what became of the launchd job: on a
  first connect it was removed, and on a re-run the previous shared server's
  job was put back and loaded, so dex keeps working as it did. The reason is
  on that line; `~/Library/Logs/dex-serve.log` has the server's own account. The usual causes are a shell whose PATH has no `uvx`,
  or another program already listening on port 47811
  (`lsof -nP -iTCP:47811 -sTCP:LISTEN`). Fix the cause and re-run Step 4.
- **dex is listed in Claude Code but fails to connect (macOS).**
  `launchctl print gui/$(id -u)/com.github.leeovery.dex.serve` says whether
  the job is loaded; if it is not, or the log shows the server failing to
  start, re-run Step 4, which writes and loads the job afresh.
- **It appears but fails to start.** The desktop entry, and on macOS Claude
  Code's launchd job, carry the PATH captured from the shell this ran in, which
  is what lets them find `uvx` at all. If Homebrew moved, or `uv` was installed after connecting, re-run the
  Step 4 command from a shell where `uvx` works.
- **A fix isn't showing up.** The server runs the engine version the anchor's
  pin names. The desktop app reads it at launch, so after a sync bumps the pin,
  relaunch the app. Claude Code's shared server on macOS notices a moved pin
  and restarts on the new release by itself within a minute or two; elsewhere,
  start a new Claude Code session.
- **The anchor instance moved or was deleted.** Both clients — on macOS,
  Claude Code's launchd job — now point at a `bin/dex` that isn't there, and a
  server that cannot start says nothing about it. Re-run Step 4 against an
  instance that is still here.
