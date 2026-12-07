# claude-swap

Multi-account switcher for Claude Code. Easily switch between multiple Claude accounts without logging out, or let it switch for you before you hit a rate limit. Track usage for every account in a live dashboard, and run accounts in parallel. Works with both the Claude Code CLI and the VS Code extension.

## Installation

### Using uv (recommended)

```bash
uv tool install claude-swap
```

### Using pipx

```bash
pipx install claude-swap
```

### From source

```bash
git clone https://github.com/realiti4/claude-swap.git
cd claude-swap
uv sync
uv run cswap help
```

### Show it in the menu bar (macOS, optional)

The dashboard can live in your menu bar: a **CS** item that drops down the live TUI when you click it — like the system Displays or Wi-Fi panels. No Dock icon, no Terminal window.

The first `cswap add` on a Mac asks *"Show the dashboard in the menu bar? [y/N]"* once. Say **y** and it is set up; say **n** (or come back later) and run:

```bash
cswap panel --install-service      # build it, put "CS" in the menu bar, start at login
```

It needs the Xcode Command Line Tools (`xcode-select --install`) — the panel is a tiny Swift app compiled on your machine the first time (about a minute; it fetches [SwiftTerm](https://github.com/migueldeicaza/SwiftTerm)). See [Menu bar panel](#menu-bar-panel-macos) for what it does and how to manage it.

### Updating

```bash
cswap upgrade          # uv/pipx installs on macOS/Linux: auto-detects and upgrades
# or run your installer directly:
uv tool upgrade claude-swap
pipx upgrade claude-swap
```

After upgrading, a menu bar panel keeps the old build until you re-run `cswap panel --install-service`.

## Usage

### Add your first account

Log into Claude Code with your first account, then:

```bash
cswap add
```

### Add more accounts

Log in with another account, then:

```bash
cswap add
```

Do not run `/logout` first: current Claude Code may revoke the refresh token stored for the account you are leaving.

### Switch accounts

Rotate to the next account:

```bash
cswap switch
```

Or switch to a specific account:

```bash
cswap switch 2
cswap switch user@example.com
cswap switch dev                # or by alias, once set with `cswap alias 2 dev`
```

Not sure which one? `cswap list` is the dashboard — every account's Fable and 7-day usage and reset times at a glance (the 5-hour limit is gone, so it is no longer listed):

```bash
cswap list
```

Or let claude-swap auto-pick by remaining quota — `cswap switch --strategy best` (most quota left) or `--strategy next-available` (skip rate-limited accounts).

**Note:** You usually don't need to restart — on Linux/Windows the new account is picked up automatically, and on macOS after the Keychain cache expires. To apply it instantly, restart Claude Code or reopen the VS Code extension tab. See [Tips](#tips) for the per-platform details.

### Automatic switching

Let claude-swap watch your usage and switch for you. When the active account's 7-day window — or, with `--model`, a model's weekly limit such as Fable — reaches the threshold (default 90%), it switches to the account with the most quota left — before you hit the limit, and safe to run while Claude Code is working:

```bash
cswap auto                     # foreground loop, polls every 60s
cswap auto --threshold 80      # switch earlier
cswap auto --model Fable       # also switch when the Fable weekly limit is hit
cswap auto --once              # single check-and-switch, for cron/scripts
cswap auto --dry-run           # log what it would do, never switch
cswap auto --strategy consume-first   # burn the soonest-resetting account first
cswap auto --strategy smart           # burn the quota that would otherwise go to waste first
```

<details>
<summary>How it behaves & advanced usage</summary>

- Runs safely alongside Claude Code: switches take the same credential locks Claude Code uses, so a swap never collides with a token refresh.
- A cooldown (default 5 min) and a hysteresis margin stop it flip-flopping near the threshold: a proactive switch only lands on an account that's below the threshold *and* better than the current one by the margin — a candidate that clears the margin is always taken, but two accounts hovering at the line never ping-pong. When every account is exhausted it keeps checking on a bounded slow cadence, waking sooner for an imminent reset.
- **Strategies** (`--strategy`, or `cswap config set autoswitch.strategy`): `best` (default) stays put until the active account nears its limit, then moves to the account with the most quota left. `consume-first` proactively keeps you on the account whose **weekly window resets soonest** — use-it-or-lose-it — switching to a sooner-resetting account (with room to spare) even below the threshold, so perishable weekly quota isn't wasted. `smart` weighs **how much** is left as well as **when** it resets: it ranks accounts by the weekly room left divided by the hours until that week resets (the burn rate you'd need to use it all). 40% left that expires in 8 hours beats 45% left for 6 days, and a fresh week is saved for later. It never lands on an account with under 10% left on its tightest window (so not one about to hit a limit), counts a shared account only up to its owner's hard limit, and below the threshold moves only when the target is clearly more perishable (1.5x the active account's rate, and at least 0.25 %/h more), behind the usual cooldown and no-return guard. `cswap switch --strategy best` and every "best pick" in the UI follow the configured strategy.
- Usage polling is adaptive — a couple of accounts per check, busy alternates watched more closely, and exhausted ones checked about every ten minutes (or slower after 429s) — so API traffic stays flat no matter how many accounts you manage.
- It fails safe: if a usage check errors it keeps trusting the last-known numbers while retries back off, and an expired token on an idle machine makes it hold rather than fail over (Claude Code refreshes the token on your next message).
- An account whose refresh token has died is quarantined and reported until you either log in with it and re-run `cswap add --slot N`, or replace its stored credentials from a known-good export — a plain `cswap import backup.cswap` replaces dead-token slots on its own (`--force` is still required to replace other existing accounts; note a stale export can carry an already-superseded token). API-key accounts are never rotated onto unless you pass `--include-api-key-accounts`.
- To hold an account out of rotation yourself — a work account you don't want touched, one you're resting — run `cswap disable <num|email>`; `cswap enable <num|email>` puts it back. Disabled accounts are skipped by auto-switch, bare `cswap switch`, and the `best` / `next-available` strategies, but stay fully managed and remain a valid explicit `cswap switch <num|email>` target. They show a `(disabled)` marker in `cswap list`, in the [TUI](#interactive-dashboard-tui), and in the [menu bar](#menu-bar-macos) — both of which also let you toggle the state in place (TUI: menu → *Disable / enable account…*; menu bar: *Disable / enable account*).
- By default only the account-wide 7-day window drives switching. The **weekly per-model limit** (e.g. Fable) is usually the one you hit first: add `--model Fable` (or `cswap config set autoswitch.model Fable`) to fold that model's window into the decision, so it switches off an account whose model quota is spent even while its 7-day window still has room.
  - **Model names** are Anthropic's own per-model `display_name`s, matched case-insensitively. The exact strings for your accounts are the per-model rows in `cswap list` (e.g. a line reading `Fable: 100%`).

For cron/systemd timers, `--once` reports the outcome in its exit code (`0` switched, `1` error, `2` nothing to do, `3` blocked — no viable target), and `--json` emits one JSON event per line:

```bash
*/5 * * * * cswap auto --once --json >> ~/.cswap-auto.log 2>&1
```

Defaults like the threshold and cooldown are configurable with `cswap config set autoswitch.threshold 80` — flags override them (see [Configuration](#configuration)).

</details>

### Account rules — limits and priorities

Give each account its own limits and a priority; the auto-switcher and the `best` / `next-available` strategies honour them:

- **swap limit** — where auto-switch starts looking for a better account while this one is active (default: the global `autoswitch.threshold`).
- **hard limit** — never use the account past this. It is not a switch target once there, and if it is the active account the engine leaves it at once, even far below its swap limit. The bare `--hard-limit` (or `--hard-limit pace`) is the **pace** limit: the share of the account's 7-day window that has already passed — 60% through the week, 60% — recomputed on every tick, so the account is never used ahead of pace and the cap needs no adjusting. A number (`--hard-limit 50`) is the fixed alternative, and `--hard-limit 50 --taper` loosens that number as the week runs out (`100 - (100 - 50) × share of the week left`: 80% with 40% left). Like a fixed limit, pace applies to whichever window is highest (7-day, or a per-model weekly one such as Fable); right after a weekly reset it is 0 until the clock has moved, and while the 7-day window's reset time is not known yet nothing but the number binds.
- **priority** — 1 is most preferred. Candidates are ranked by priority first, then by usage; while a lower-priority account is active, the engine returns to a higher-priority one as soon as it is healthy again.

```bash
cswap rule                                   # every account's rule (a pace limit shows its current number)
cswap rule 3 --priority 2 --hard-limit       # a borrowed backup: only when mine are out, never ahead of its week
cswap rule 3 --priority 2 --hard-limit 50    # ... or only to a fixed 50%
cswap rule 1 --swap-limit 95                 # leave this account a little later than the global threshold
cswap rule 3 --reset                         # back to the defaults
```

Example: two accounts of your own (priority 1) and a friend's backup (priority 2, hard limit pace). Auto-switch routes between your own two by usage; when both are spent it moves to the backup; the moment the backup reaches where its owner's week stands — say 40%, three days in — it returns to whichever of yours has room, even though both are past their swap limits, and it does not land on the backup again until the week has moved on. The TUI shows each rule on the account card (a red tick on the bars marks the hard limit, moving along with the week for a pace one) and edits it under *Account rules…*, where `pace` is accepted in the hard-limit field.

### Run multiple accounts at the same time (session mode)

Launch Claude Code as a specific account in the current terminal only — every other terminal and the VS Code extension stay on your default account, so two accounts can work in parallel.

```bash
cswap run 2                     # launch Claude Code as account 2, here only
cswap run user@example.com      # by email
cswap run 2 -- --resume         # everything after '--' is forwarded to claude
cswap run 2 --share-history     # share your chat history with this account too
cswap run 2 --require-session   # refuse rather than run plain claude if 2 is the default login
```

Sessions use your normal `~/.claude` setup (settings, CLAUDE.md, skills, MCP servers, etc.), but each account keeps its own chat history — pass `--share-history` if you want your accounts to continue the same conversations.

Running the account that is already your default login launches plain `claude` on that login instead of a session (a second copy of the active credential would go stale). Scripts that need the isolation guaranteed can pass `--require-session`, which refuses in that case instead.
  
A session refreshes its own copy of the account's token, so once it exits, the credential it rotated is captured back into the account's stored backup before a switch or usage check uses that backup. While a session is still running, `cswap switch` refuses to move the default login onto its account if the stored backup has already fallen behind (activating it could only fail); exit the session first, or pick another account. While a session runs, its account's usage is read with the session's own credential and never refreshed by cswap; a read the server refuses shows as token expired, and is not requested again, until the session renews the credential on its next call.

<details>
<summary>Sharing details — MCP servers & chat history</summary>

- With `--share-history`, a session started under one account shows up in `--resume` under the others, and nothing already saved is lost.
- User-scope MCP servers (`claude mcp add -s user`) are mirrored from your default profile on every launch — manage them there; changes made inside a session don't persist. Definitions are copied as-is (including inline `env`/`headers` values), but MCP OAuth logins are not — HTTP servers may ask you to authenticate once per profile via `/mcp`.
- `--no-share` turns sharing off and removes the mirrored MCP config (profiles that never mirrored are left alone).

</details>

<details>
<summary>Map accounts to directories — auto-pick per repo</summary>

Bind a directory to an account, and a bare `cswap run` there launches that account in session mode — e.g. work account in work repos, personal elsewhere:

```bash
cswap map 2 ~/work/client-app   # map a directory to account 2
cswap map user@example.com      # map the current directory
cswap map                       # list mappings
cswap unmap ~/work/client-app   # remove one (defaults to current directory)

cd ~/work/client-app/src
cswap run                       # → account 2, session mode
```

Subfolders inherit the nearest mapped ancestor. In an unmapped directory, `cswap run` just launches plain `claude` with your default login. Mappings are per-machine (not part of `cswap export`) and are cleaned up when their account is removed.

</details>

### Interactive dashboard (TUI)

Run `cswap` on its own (or `cswap tui`) for the full-screen dashboard: live usage for every account, switching, and the auto-switcher, all keyboard-driven. Works on macOS, Linux, and Windows.

The terminal dashboard uses a searchable table, with one row per account and full usage details for the selected row.

Use the arrow keys to select an account, **Enter** or **s** to switch, **/** to search, and **m** for actions on the selected account. Each usage cell shows how much is used and how long until that window resets (`47% · 2h 13m`); full reset times and per-model quotas live in the selected account's detail area. An asterisk beside a percentage marks a reading older than five minutes (inactive accounts are polled every 5–10 minutes) — still the best number known, shown for reference. A window whose reset time has passed reads `0% · just reset` until the next check confirms it.

**★ Best pick.** The account auto-switch would choose right now, under your configured strategy, is starred in the table, the cards, `cswap list`, `cswap list --compact`, the auto-switch view's *Next best* list and the menu bar, with the reason (`62% left this week · resets in 1d 4h`). Accounts that cannot be picked say why and when they're back (`Fable limit · back in 22h`, `owner cap · back in 1d 9h`). The menu bar's *Switch to best* names its target before you click it.

**Reading the bars.** Every bar carries a white `│` at the share of its window that has already gone by: fill past that mark means the account is being used faster than an even pace. The yellow `┃` is the auto-switch point and the red `┃` an owner's hard limit.

To remove a local account, select it and press **Delete**, or choose **Remove selected account locally** under **m → Actions**, then confirm.

The macOS menu bar panel shows this same account table. In the auto-switch view, `t` sets the threshold, `m` cycles the per-model limit (off → Fable → all), and `l` goes live; all three are saved, so the view reopens the way you left it. The engine in that view runs only while the view is open — for always-on switching use `cswap auto` or the menu bar.

For a compact CLI roster, use `cswap list --compact`. Add `--search TEXT` to find an account; it also works with `--json`.

### Use cswap accounts in T3

For automatic account discovery, open **Actions → T3 account sync** in the terminal dashboard, or press **i** in the auto-switch view. Enable **Automatically sync all accounts to T3** and save. cswap adds named Claude providers for your accounts, updates their names/profiles, and removes its provider entries when accounts leave your cswap roster. Providers you configured manually are preserved.

The same setting is available from the CLI:

```bash
cswap t3 enable                    # enable and sync now
cswap t3 status                    # show settings, provider count and last error
cswap t3 sync --once               # explicitly sync once
cswap t3 sync                      # keep syncing in this process; Ctrl-C to stop
cswap t3 disable                   # stop automatic sync, keep existing providers
```

Automatic sync runs while the terminal UI, auto-switch engine or menu bar app is running. By default it checks every 60 seconds; `cswap config set t3.intervalSeconds 30` changes that interval. `cswap t3 sync` also provides a standalone watcher. The toggle is off by default, and enabling it performs an immediate pass.

The target is T3's watched `~/.t3/userdata/settings.json` file (or `$T3CODE_HOME/userdata/settings.json`). If T3 uses another data directory, enter its settings path in the modal or run `cswap t3 enable --settings-path /path/to/settings.json`. T3 must have created the file first. Changes are merged and written atomically, with retries for detected concurrent edits. Malformed settings or an unreadable cswap roster stop the pass rather than removing providers. No account tokens are copied into T3's settings.

Provider names use the account's full email address, so its identity stays clear even if you rename its cswap alias. Existing generated names are updated on the next sync, including paused entries. The active default login is labeled **email@example.com · active** and follows `cswap switch`. Other accounts use isolated cswap session profiles. When an account becomes the default login, an existing pinned provider for it is paused; use the entry marked **active** while it is the default. Its pinned provider is re-enabled when it is no longer the default. This avoids preparing a second copy of the active credential. If a profile cannot be prepared, the sync report identifies that account, keeps an existing provider entry paused, and retries on a later pass. API-key profiles are not supported yet. Existing T3 conversations are not deleted when a provider is removed, but they need an available compatible provider to continue.

For manual setup of a single account, choose **Set up this account in T3** from the terminal dashboard's selected-account actions, or run:

```bash
cswap t3 prepare work
cswap t3 prepare 2 --json
```

`prepare` prints the name, binary path, and `CLAUDE_CONFIG_DIR` path to enter when adding a Claude instance in T3 **Settings → Providers**. This individual-account command remains manual; use automatic sync above to register the whole roster. Prepare profiles on the machine where T3 runs Claude. Its JSON output contains setup metadata, never tokens.

The current default Claude login uses T3's default config directory and follows `cswap switch`. To pin that account to a separate T3 provider, switch the default login to another account first, then prepare it again. This avoids making a second live copy of the same login's refresh token. API-key accounts are not supported by cswap session profiles yet. Existing T3 threads cannot move between Claude providers with different config directories; select a prepared provider when creating a new thread.

### Refresh expired tokens

If an account's token expires, log back into Claude Code with that account and re-run:

```bash
cswap add
```

This will update the stored credentials without creating a duplicate.

**Don't give up on the first failure.** When cswap's usage poll refreshes an
inactive account's token and the server answers `invalid_grant`, that account
is normally marked *re-login needed* right away. If you'd rather cswap keep the
stored token in use and retry a few times first — useful when the same account
is shared across machines and an occasional token rotation on one machine can
momentarily reject the other's copy — raise the strike buffer:

```bash
cswap config set autoswitch.deadTokenStrikes 3   # tolerate 3 invalid_grants, ~20 min, before re-login
```

Each retry is spaced by the failure backoff (~10 min). This can't revive a
token the server has genuinely revoked (a real logout, or a rotation that moved
the live token to another machine) — the stored access token still expires in a
few hours — so a truly dead lineage still ends at *re-login needed*; the buffer
only stops premature give-up on a transient or one-off rejection. Default `1`.

### Other commands

```bash
cswap run 2                     # Run an account in this terminal only (session mode)
cswap auto                      # Auto-switch when nearing rate limits (see above)
cswap config                    # Show or edit settings (see Configuration below)
cswap list                      # Show all accounts with Fable/7d usage and reset times
cswap list --token-status       # Add source-labelled OAuth token diagnostics
cswap status                    # Show current account
cswap add --slot 3              # Add account to a specific slot (prompts before overwrite)
cswap add --alias dev           # Add account and give it a short alias
cswap remove 2                  # Remove an account
cswap disable 2                 # Hold an account out of auto-rotation (keeps its login)
cswap enable 2                  # Return a disabled account to rotation
cswap alias 2 dev               # Give an account a short alias (usable anywhere NUM|EMAIL is)
cswap alias 2 --unset           # Remove an account's alias
cswap alias                     # List all aliases
cswap move 2 1                  # Assign an account to a slot (relocates to an empty slot, swaps if taken)
cswap unclaimed                 # List stashed credential entries (slot + why they were stashed)
cswap unclaimed --purge ID      # Drop one (deletes its bytes; recover with /login + `cswap add`)
cswap tui                       # Interactive dashboard (also: bare `cswap`)
cswap panel                     # macOS: the dashboard as a menu bar drop-down (foreground)
cswap panel --install-service   # macOS: keep "CS" in the menu bar, start at login
cswap upgrade                   # Upgrade claude-swap to the latest version
cswap purge                     # Remove all claude-swap data
```

The original flag spellings (`cswap --switch`, `cswap --list`, ...) keep working.

## Tips

- **Do you need to restart after switching?** Usually not. On **Linux and Windows**, credentials are stored in a file and Claude Code re-reads them whenever that file changes, so the new account takes effect on your next message — no restart needed. On **macOS**, credentials live in the Keychain, which Claude Code caches for about 30 seconds; a running session picks up the switch once that cache expires. Restart Claude Code (or close and reopen the VS Code extension tab) only if you want the change to apply instantly.
- **Continuing sessions after switching:** You can keep using the same Claude Code session after switching — run `cswap switch` in any terminal and carry on. If you'd prefer a clean start, close and reopen Claude Code (or the VS Code extension tab) and use `--resume` to pick your previous session. Either way, the first message on the new account may use extra usage as its conversation cache rebuilds.

## How it works

- Backs up OAuth tokens and config when you add an account
- Swaps only the account-specific Claude login when you switch accounts;
  live account-independent OAuth state (such as MCP server logins) is
  preserved instead of being overwritten by a slot's older snapshot
- Account credentials stored securely using platform-appropriate methods
- Switches (manual and automatic) hold Claude Code's own credential locks while writing, so a swap never interleaves with a token refresh
- Auto-switch freshens a target's token before activating it, and quarantines accounts whose refresh token has died (recover by re-adding it with `cswap add --slot N`, or by replacing its stored credentials from a known-good export — a plain `cswap import backup.cswap` replaces dead-token slots automatically)
- Usage numbers refresh every few minutes — faster for an account being used or close to switching, slower for idle ones — keeping cswap comfortably inside Anthropic's rate limits however many dashboards you keep open on a machine. An age note like `· 6m ago` just means the next scheduled check hasn't come yet, not that something is stuck.

## Data locations

| Platform | Credentials | Config backups |
|----------|-------------|----------------|
| Windows | File-based (inside the backup directory, under `credentials/`) | `~/.claude-swap-backup/` |
| macOS | macOS Keychain | `~/.claude-swap-backup/` |
| Linux / WSL | File-based (inside the backup directory, under `credentials/`) | `${XDG_DATA_HOME:-~/.local/share}/claude-swap/` |

Session-mode profiles (`cswap run`) live under the backup directory in `sessions/`. Tool preferences (`settings.json`) and auto-switch state (`autoswitch_state.json` — cooldown and quarantined accounts; delete it to reset) live in the backup directory root.

On Linux/WSL, set `XDG_DATA_HOME` to override the default location.

## Menu bar panel (macOS)

A **CS** status item whose click drops down the full interactive dashboard — the same TUI as `cswap`, in an embedded terminal, one click from anywhere. Arrow keys, `s` / `w` / `q`, the account menu, rules, themes: everything works as in a terminal. Click elsewhere to dismiss; the dashboard keeps running behind it and reopens instantly. Right-click **CS** to restart the dashboard or quit.

```bash
cswap panel --install-service      # build (first time), put "CS" in the menu bar, start at login
cswap panel --service-status       # installed? loaded? pid?
cswap panel --uninstall-service    # remove it from the menu bar and from login
cswap panel                        # run it in the foreground instead (dies with the terminal)
```

- **Sizing.** The panel shows the same account table as `cswap` in a terminal, one row per account up to 14 (past that the table scrolls), with the selected account's bars below. It re-measures every time you open it, so accounts added later are picked up.
- **Build.** The panel is a small Swift app (`src/claude_swap/panel/`) compiled on your machine into the backup root (`~/.claude-swap-backup/panel/`) — never into site-packages — and rebuilt only when its sources or the cswap version change. It needs the Xcode Command Line Tools: `xcode-select --install`. The first build fetches SwiftTerm from GitHub.
- **launchd.** The agent is `~/Library/LaunchAgents/com.cswap.panel.plist`, logging to `~/Library/Logs/com.cswap.panel.{log,err}`. After `cswap upgrade`, re-run `--install-service` to rebuild for the new version.
- **Menu bar vs. menu bar panel.** This panel shows the *dashboard*. The older [`cswap menubar`](#menu-bar-macos) below is a native drop-down *menu* (usage lines, click-to-switch) — lighter, no build step, but not the TUI. Run either or both.

## Menu bar (macOS)

<details>
<summary>Optional macOS menu bar app — usage at a glance, click to switch</summary>

Needs the `menubar` extra (macOS only):

```bash
uv tool install 'claude-swap[menubar]'   # or: pipx install 'claude-swap[menubar]'
cswap menubar
```

Shows every account's Fable / 7d / spend usage and switches with a click (specific / rotate / best / next-available), plus the TUI's add / disable-enable / remove / refresh actions. Enable *Settings → Auto-switch accounts* to run the same engine as [`cswap auto`](#automatic-switching) in the background; it shares the `autoswitch.*` settings, so the menu bar and CLI stay in sync. Off until you turn it on.

**Keep it running without a terminal.** `cswap menubar` runs in the foreground, so the status item dies with the terminal that started it and does not come back after a reboot. `--install-service` hands it to launchd instead — starts at login, restarts on crash, no `.app` bundle:

```bash
cswap menubar --install-service     # start now, and at every login
cswap menubar --service-status      # installed? loaded? pid?
cswap menubar --uninstall-service   # stop it and remove the plist
```

The agent lives at `~/Library/LaunchAgents/com.cswap.menubar.plist` and logs to `~/Library/Logs/com.cswap.menubar.{log,err}`. It pins the `cswap` console script, whose path survives an upgrade — but the running process keeps the old build until it restarts, so after `cswap upgrade` either re-run `--install-service` or `launchctl kickstart -k gui/$(id -u)/com.cswap.menubar`.

</details>

## Advanced

### Configuration

Tool preferences live in `settings.json` in the backup root; `cswap config` reads and edits it with validation, so you never have to find the file or guess valid ranges.

<details>
<summary>Commands & usage</summary>

```bash
cswap config                              # list effective settings ("(default)" = not set)
cswap config get autoswitch.threshold
cswap config set autoswitch.threshold 80  # validated: rejects out-of-range values loudly
cswap config set autoswitch.model Fable   # per-model switching (see "auto"); Fable,Opus for several
cswap config set ui.inactiveCards mini    # dashboard: one-line rows for non-active accounts
cswap config unset autoswitch.threshold   # back to the default
cswap config path                         # where settings.json lives
```

`cswap config --help` lists every key with its valid range and default. Hand-editing the file still works — `cswap config` is just a safer front door. `list` and `get` take `--json` for scripting.

</details>

### Backup and migration

Move account data between machines or back it up:

```bash
cswap export backup.cswap                    # All accounts to a file
cswap export backup.cswap --account 2        # One account
cswap export backup.cswap --full             # Include full ~/.claude.json and credential object (same-PC backup)
cswap import backup.cswap                    # Skips accounts that already exist
cswap import backup.cswap --force            # Overwrite existing
```

Each account travels with its alias and its [rule](#account-rules--limits-and-priorities) (priority, swap limit, hard limit), so a second machine gets the same switching behaviour for accounts it did not have yet. An account the destination already manages keeps the rule set there — even with `--force`, which replaces credentials, not preferences.

The export file is plaintext JSON and, by default, carries only each account's own login — machine-shared MCP/plugin OAuth tokens and the device token stay on the source machine (`--full` keeps everything, for same-PC backups). If you need encryption, pipe through your tool of choice (e.g. `cswap export - | gpg -c > backup.gpg`).

If an imported account is the one you're currently logged in as, activate the imported credentials with `cswap switch N --force` (a plain `switch` to the current account is a safe no-op and won't touch the import).

### JSON output for scripting

Add `--json` to `list`, `status`, or `switch` to emit a single machine-readable JSON object on stdout (human-readable notices go to stderr). Useful for scripting auto-swap and quota tracking.

```bash
cswap list --json                   # all accounts with usage/quota
cswap status --json                 # current active account
cswap switch --strategy best --json # switch, then report the result
cswap switch 2 --json
```

<details>
<summary>Example output & schema notes</summary>

```json
{
  "schemaVersion": 1,
  "activeAccountNumber": 2,
  "accounts": [
    { "number": 2, "email": "you@example.com", "active": true, "usageStatus": "ok",
      "usage": { "fiveHour": { "pct": 25.0, "resetsAt": "2026-06-22T23:29:59Z" },
                 "sevenDay": { "pct": 16.0, "resetsAt": "2026-06-26T17:59:59Z" } } }
  ]
}
```

Every payload carries a `schemaVersion` (currently `1`); on a handled error stdout is `{"schemaVersion":1,"error":{...}}` with a non-zero exit code. `--switch`/`--switch-to` report `{"switched": true|false, "from": …, "to": …, "reason": …}`.

Usage is served from a per-account cache: when the usage API is briefly unreachable, the last-known numbers are shown instead of nothing (the human view marks them with their age, e.g. `· 2m ago`). Rows with decision-trusted usage carry additive `usageFetchedAt`/`usageAgeSeconds` fields telling you how old the measurement is. Whenever `usage` is null but a last-known measurement exists — data too old to drive a decision (`usageStatus` stays `unavailable`), or a row in a non-`ok` state such as `token_expired` — additive `lastGoodUsage`/`lastGoodFetchedAt`/`lastGoodAgeSeconds` fields preserve the human display without making the account actionable. When `usage` is null and nothing else explains it (`usageStatus` is `unavailable`), an additive `usageError` names the last fetch failure by kind (e.g. `http-429`, `timeout`) and, while the cache is backing off from it, `usageRetryAt` gives the time of the next attempt. These fields apply to list rows and the managed active row from `status --json`. An account held out of rotation with `cswap disable` carries an additive `"disabled": true` on its row (absent otherwise).

A row carries an additive `loginExpiresAt` (ISO-8601 UTC) when the stored login records when its refresh token expires, which is the moment the slot will need a fresh `/login` and `cswap add --slot N`; a script can warn a few days ahead instead of discovering `relogin_required`. Absent when Claude Code recorded no such date for that login.

An account row also carries an additive `alias` field once one is set with `cswap alias` (e.g. `"alias": "dev"`); accounts without one simply omit the key.

Weekly windows (`sevenDay` and per-model `scoped` entries — never `fiveHour`) additively carry pace fields once the week is ~a day old: `expectedPct` (where usage would sit if spread evenly across the week) and `aheadOfPace` (`true` when meaningfully above that — the same signal the human views show as an `(ahead)`/`(ahead of pace)` marker). `projectedExhaustionAt`/`willLastToReset` extrapolate the current rate into an ETA to 100% and a yes/no "will it last to the reset"; they stay `--json`-only since a linear projection is too rough to present as fact in the UI.

</details>

`cswap auto --json` emits an event *stream* instead — one JSON object per line (`{"schemaVersion":1,"event":"switch","ts":…, …}` with kinds like `poll`, `switch`, `no-switch`, `account-quarantined`, `all-exhausted`, `error`). The contract is additive: new kinds and fields may appear, so scripts should ignore unknown ones.

### Add an account from a raw token or API key

If you only have a long-lived setup-token (e.g., produced by `claude setup-token`)
or a managed API key (`sk-ant-api...`) and you don't want to log in via the browser
flow first — useful on headless servers or when receiving a token from another
machine — register it directly. The token type is auto-detected:

```bash
cswap add-token sk-ant-oat01-...             # OAuth setup-token
cswap add-token sk-ant-api03-...             # managed API key
cswap add-token sk-ant-oat01-... --slot 3
cswap add-token - --slot 3                   # read token from stdin
cswap add-token --email user@example.com     # optional label override
```

`--email` is optional; omitted values use `setup-token-{slot}@token.local`
(or `api-key-{slot}@token.local` for API keys). No Anthropic API calls are made.

**API-key accounts.** An `sk-ant-api...` value registers a managed API-key account
(the kind Claude Code uses after `/login` with a key) rather than an OAuth
setup-token. It switches like any other account; since API keys have no subscription
quota, they show no usage and the usage-aware `switch` strategies never skip them as
rate-limited.

## Uninstall

Remove all data:

```bash
cswap purge
```

Then uninstall the tool:

```bash
uv tool uninstall claude-swap
# or
pipx uninstall claude-swap
```

## Requirements

- Python 3.12+
- Claude Code installed and logged in

## License

MIT
