# claude-switch

Switch the Claude desktop app on macOS between the Claude accounts and plans you use, in one
step, with every Claude Code session showing in the new sidebar.

Unofficial and not affiliated with Anthropic. It reads and writes the Claude app's own local
files, and their layout can change with any app update.

## Why

Code-tab chat transcripts are shared by every account on the Mac (`~/.claude/projects`), but the
sidebar entries are kept per account and per organization
(`~/Library/Application Support/Claude/claude-code-sessions/<account>/<org>/`). Moving work to
another account meant: Sign out, sign in to the other account, copy the sidebar entries over,
quit and reopen Claude. "Sign out" also ends that sign-in on Anthropic's side, so every switch
needed a fresh sign-in.

## What one run does

1. Quits Claude. If sessions are running, Claude asks first; Cancel stops the run and nothing changes.
2. Saves the current account's claude.ai sign-in cookies.
3. Puts the chosen account's saved cookies in place, set to open on the chosen plan.
4. Copies the newest copy of every Code session from every account on this Mac into the chosen
   account's sidebar folders, and merges session presets.
5. Reopens Claude and watches its log to confirm it signed in.

For an account with no saved sign-in yet, Claude opens its sign-in page. Sign in once and the run
finishes by itself (it restarts Claude one more time to load the sidebar).

## Requirements

macOS, the Claude desktop app in `/Applications`, and `/usr/bin/python3` (3.9 or later, part of
the Xcode Command Line Tools). No packages to install.

## Install

```bash
git clone https://github.com/hanwCal/claude-switch.git ~/claude-switch
mkdir -p ~/.local/bin && ln -s ~/claude-switch/claude_switch.py ~/.local/bin/claude-switch
```

Make sure `~/.local/bin` is on your `PATH`, or link it into another folder that is.

Optional one-click app (it calls `~/.local/bin/claude-switch`):

```bash
osacompile -o ~/Applications/"Claude Switch.app" ~/claude-switch/ClaudeSwitch.applescript
```

## Use

| Command | What it does |
|---|---|
| `claude-switch` | Lists each account's plans with the last usage Claude recorded; Enter picks the one with the most room left |
| `claude-switch work-team` | Switches to an account on a plan, by its name in the list |
| `claude-switch work` | Switches straight to an account (label, email, or account id prefix), on its last plan |
| `claude-switch work team` | The same as `work-team` (plan name or organization id prefix) |
| `claude-switch sync` | Stays on the current account; refreshes its sidebar and reopens Claude |
| `claude-switch add` | Signs in one more account (the others stay signed in) |
| `claude-switch list` | Shows accounts, their plans, saved sign-ins, and usage |
| `claude-switch label 1a2b team` | Names an account or a plan (id prefix, or a name from the list) |
| `--dry-run` | Shows the plan and changes nothing |

The first time, macOS asks whether Terminal (or Claude Switch) may control Claude. That is how it
quits the app.

Started from a Claude Code chat inside the desktop app, it detaches itself (quitting Claude ends
that chat) and writes its progress to `~/Library/Logs/claude-switch.log`.

## Plans

A plan here is an organization the account works in (a personal plan, a seat in a team plan,
and so on); each has its own usage limits. An account can have several, and several accounts
can share one organization while each keeps its own limit there.

- The list shows every organization an account used for at least 5 hours in Claude's kept logs,
  one line per account and plan, named `account-plan` (for example `work-personal`, `work-team`):
  - account: your label, else the part of the email before the @, else the account id prefix.
    Emails come only from records that name the account and its email together: the Claude Code
    CLI's sign-ins (`~/.claude.json` and its backups) and, when run inside a Code session, that
    session's account. They are remembered in `accounts.json`. An account with no such record
    shows its id until you name it with `claude-switch label`.
  - plan: your label; else `personal` for an organization recorded as "<email>'s Organization",
    or for the account's only plan no other account here uses; else the recorded organization
    name; else the organization id prefix.
  - two accounts with the same name get their id prefix added.
- Claude stores usage readings per organization only, so each reading is credited to the
  account that was signed in when Claude took it (from the sign-in events in its log).
  Readings that never went above 0% are marked, and are not picked by default.
- The plan Claude opens on is set by the `lastActiveOrg` cookie. Each time claude-switch quits
  Claude, it remembers that cookie for the plan Claude was on. The cookie only names the
  organization, so it works for every account that belongs to it.
- For a plan claude-switch has not seen yet, the switch opens on the account's last plan; pick
  the plan once in Claude's account menu (its sidebar already has the sessions), and later
  switches go straight there.

## How sessions are copied

- A session missing from a sidebar folder is added.
- An existing entry is replaced only when another account has newer activity in it. A session
  that was only opened elsewhere is left alone, so it does not pick up that organization's
  connector settings.
- Stars stay. Sessions you deleted in a folder are not added back. Entries whose transcript is
  missing are skipped.
- Target folders: the account's main organization (from the app's log, or the folder it wrote
  to last) plus every organization folder of that account that already holds sessions. Copies
  are APFS clones, so they take almost no disk space.

## Where things are stored

`~/Library/Application Support/claude-switch/` (mode 700):

- `accounts.json`: labels, emails, and last plan per account; plan labels and plan cookies.
- `signins/<account>.json`: that account's claude.ai cookies exactly as the app stores them
  (values stay encrypted with the app's "Claude Safe Storage" Keychain key).
- `backups/`: the last 10 runs, each with the target account's sidebar folder, the app's
  `Cookies` file, and the presets file.

Treat this folder like a password store.

## Caveats

- Do not use the app's own "Sign out" to change accounts. It ends that sign-in on Anthropic's
  side, and that account then needs `claude-switch add` (or a switch to it) once more.
- It depends on undocumented details of the app: file names, cookie names, and log lines. Run
  with `--dry-run` after an app update.
- Status: switching with saved sign-ins works in the real app (December 2026). Claude can still
  ask you to sign in again after a switch. If it does not accept a restored sign-in, it shows its
  sign-in page and the run waits for you to sign in.
- Quitting Claude stops sessions that are running. Copied sessions keep the connector settings
  of the organization they came from; connectors may need reconnecting.

## Testing without touching the app

Point it at a copy of the app's data and keep it from quitting or opening Claude:

```bash
CLAUDE_SWITCH_APP_DIR=/path/to/copy CLAUDE_SWITCH_STATE_DIR=/path/to/state \
CLAUDE_SWITCH_NO_APP=1 claude-switch sync
```

`CLAUDE_SWITCH_LOG_DIR` points it at a different Claude log folder.
