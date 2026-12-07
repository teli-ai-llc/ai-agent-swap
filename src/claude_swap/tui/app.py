"""The claude-swap Textual application.

Owns the snapshot poll loop and every mutating action (switch/add/remove),
so the main screen and the auto view drive the same code paths. Blocking
switcher work always runs in thread workers — the UI loop never touches file
locks, keychain subprocesses, ssh, or the network.

``snapshot`` is the accounts of the machine on screen: this one, or another
machine read over ssh (machines.py). An action follows the machine on
screen too: on another machine's tab, Switch switches that machine.
"""

from __future__ import annotations

import time
from dataclasses import replace
from functools import partial

from textual.app import App
from textual.binding import Binding
from textual.reactive import reactive
from textual.worker import WorkerState

from claude_swap import printer
from claude_swap.models import AccountsSnapshot
from claude_swap.snapshot_source import account_identity
from claude_swap.settings import (
    SETTING_SPECS,
    counted_models,
    format_setting_value,
    load_settings,
    load_ui_settings,
    set_setting,
)
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.tui.autoview import AutoScreen
from claude_swap.tui.data import ActionResult, SnapshotSource, format_duration, run_action
from claude_swap.tui.dialogs import ChoiceModal, OptionsForm, OptionsModal
from claude_swap.tui.home import HELP_TEXT, HomeScreen
from claude_swap.tui.machines import MachinesMixin
from claude_swap.tui.modals import (
    AddTokenModal,
    ConfirmModal,
    OutputModal,
    TokenForm,
    T3SyncForm,
    T3SyncModal,
)
from claude_swap.tui.theme import CSWAP_DARK, CSWAP_LIGHT


class CswapApp(MachinesMixin, App):
    """claude-swap interactive dashboard."""

    TITLE = "claude-swap"
    CSS_PATH = "cswap.tcss"
    # No command palette: every action is a key named in the footer.
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [Binding("ctrl+t", "toggle_theme", "Theme")]

    POLL_INTERVAL_S = 3.0  # matches the old watch view's recapture cadence
    # Snapshot age stays hidden while polling is healthy (age never exceeds
    # ~POLL_INTERVAL_S); past this it surfaces as a staleness alarm. 60s also
    # keeps format_duration in whole minutes, so the note never ticks per
    # second.
    SNAPSHOT_AGE_NOTE_S = 60.0

    #: The accounts of the machine on screen (see ``view``).
    snapshot: reactive[AccountsSnapshot | None] = reactive(None)
    refresh_status: reactive[str] = reactive("")
    busy: reactive[bool] = reactive(False)
    #: The other machine on screen, by name; None is this machine.
    view: reactive[str | None] = reactive(None)
    #: Why the machine on screen could not be read, or "".
    remote_error: reactive[str] = reactive("")
    #: Bumped when the machine list, or a machine's reachability, changes.
    machines_version: reactive[int] = reactive(0)

    def __init__(
        self,
        switcher: ClaudeAccountSwitcher,
        *,
        detected: str | None = None,
    ) -> None:
        super().__init__()
        self.switcher = switcher
        self._detected = detected  # terminal background sensed pre-driver, or None
        self._init_machines()
        self.source = SnapshotSource(switcher)
        self._store_only = False
        self._full_next = False
        self._normal_refreshing = False
        self._store_refreshing = False
        self._normal_started_at: float | None = None
        self._refresh_generation = 0
        self._applied_generation = 0
        self._last_refresh_error = ""
        # The auto-switch threshold, drawn as a tick on the status strip's
        # bars everywhere. Missing/invalid settings fall back to the default.
        try:
            loaded = load_settings(switcher.backup_dir)
            self.threshold_pct: float | None = loaded.threshold
            # What the ★ best pick ranks by: the engine's window set, so the
            # badge names the account it would choose.
            self.routing_models = counted_models(loaded.model)
        except Exception:
            self.threshold_pct = None
            self.routing_models = counted_models(None)
        try:
            self._theme_name = load_ui_settings(switcher.backup_dir).theme
        except Exception:
            self._theme_name = "auto"

    def on_mount(self) -> None:
        self.register_theme(CSWAP_DARK)
        self.register_theme(CSWAP_LIGHT)
        resolved = self._resolved_theme()
        # We own the theme; $TEXTUAL_THEME is intentionally not honoured.
        self.theme = f"cswap-{resolved}"
        printer.set_theme(resolved)
        self.push_screen(HomeScreen())
        self.set_interval(self.POLL_INTERVAL_S, self._tick)
        self.set_interval(1.0, self._update_refresh_status)
        self._tick()

    # -- snapshot poll loop ---------------------------------------------------

    def _tick(self) -> None:
        """Start one eligible refresh lane.

        Normal mode prefers the fetch-enabled lane. When that lane is blocked,
        the poll tick may still observe another process's store update through
        one store-only lane. Auto mode already has an engine fetching, so it
        launches only store-only snapshots.
        """
        if self._store_only:
            self._start_store_refresh()
        elif self._tick_remote(now=self._full_next):
            # Another machine is on screen: it is read over ssh instead.
            self._full_next = False
        elif not self._normal_refreshing:
            full, self._full_next = self._full_next, False
            self._start_normal_refresh(full=full)
        else:
            self._start_store_refresh()

    def _start_normal_refresh(self, *, full: bool) -> None:
        if self._normal_refreshing:
            return
        self._normal_refreshing = True
        self._normal_started_at = time.time()
        generation = self._next_refresh_generation()
        self._update_refresh_status()
        self.run_worker(
            partial(self._refresh_blocking, generation, "normal", full, False),
            thread=True,
            group="refresh-normal",
            exit_on_error=False,
            name="snapshot-refresh",
        )

    def _start_store_refresh(self) -> None:
        if self._store_refreshing:
            return
        self._store_refreshing = True
        generation = self._next_refresh_generation()
        self._update_refresh_status()
        self.run_worker(
            partial(self._refresh_blocking, generation, "store", False, True),
            thread=True,
            group="refresh-store",
            exit_on_error=False,
            name="snapshot-store-refresh",
        )

    def _next_refresh_generation(self) -> int:
        self._refresh_generation += 1
        return self._refresh_generation

    def _refresh_blocking(
        self, generation: int, lane: str, full: bool, store_only: bool
    ) -> None:
        if lane == "normal" and not store_only:
            from claude_swap.t3_sync import run_auto_sync_quietly
            run_auto_sync_quietly(self.switcher)
        snap = self.source.take(full=full, store_only=store_only)
        self.call_from_thread(self._apply_snapshot, generation, lane, snap)

    def _apply_snapshot(
        self, generation: int, lane: str, snap: AccountsSnapshot
    ) -> None:
        if lane == "normal":
            self._normal_refreshing = False
            self._normal_started_at = None
        else:
            self._store_refreshing = False
        self._last_refresh_error = ""
        if generation >= self._applied_generation:
            self._applied_generation = generation
            self._local_snapshot = snap
        elif self._local_snapshot is not None:
            # A later-started store repaint owns account metadata, but the
            # older worker may have completed a genuinely newer provider fetch.
            # SnapshotSource has already rejected per-account regressions, so
            # merge its canonical usage rows without restoring stale metadata.
            current = self._local_snapshot
            incoming = {acc.number: acc for acc in snap.accounts}
            accounts = tuple(
                replace(acc, usage=other.usage)
                if (
                    (other := incoming.get(acc.number)) is not None
                    and account_identity(acc) == account_identity(other)
                )
                else acc
                for acc in current.accounts
            )
            self._local_snapshot = replace(
                current,
                accounts=accounts,
                taken_at=max(current.taken_at, snap.taken_at),
            )
        if self.view is None:
            self.snapshot = self._local_snapshot
        self._update_refresh_status()

    def _update_refresh_status(self) -> None:
        parts: list[str] = []
        now = time.time()
        if self.snapshot is not None:
            age = max(0.0, now - self.snapshot.taken_at)
            if age >= self.SNAPSHOT_AGE_NOTE_S:
                parts.append(f"snapshot {format_duration(age)} ago")
        if self._normal_refreshing and self._normal_started_at is not None:
            elapsed = now - self._normal_started_at
            if elapsed >= self.POLL_INTERVAL_S:
                parts.append(f"refreshing {format_duration(elapsed)}")
        self.refresh_status = " · ".join(parts)

    def request_refresh(self, *, full: bool = False) -> None:
        if full:
            self._full_next = True
        if self.view is not None:
            # asked for, so the other machine is read now, not when next due
            self._remote_read_at.pop(self.view, None)
        self._tick()

    def set_store_only(self, value: bool) -> None:
        """Auto screen: the engine fetches, the poller only reads the store."""
        self._store_only = value
        self.request_refresh()

    def on_worker_state_changed(self, event) -> None:
        if event.state is not WorkerState.ERROR:
            return
        if event.worker.group == "refresh-remote":
            self._remote_reading.clear()
        elif event.worker.group in {"refresh-normal", "refresh-store"}:
            if event.worker.group == "refresh-normal":
                self._normal_refreshing = False
                self._normal_started_at = None
            else:
                self._store_refreshing = False
            self._update_refresh_status()
            msg = str(event.worker.error)
            if msg != self._last_refresh_error:
                self._last_refresh_error = msg
                lane = "store refresh" if event.worker.group == "refresh-store" else "refresh"
                self.notify(
                    f"{lane.capitalize()} failed: {msg}", severity="warning", timeout=6
                )
        elif event.worker.group == "action":
            self.busy = False
            self.notify(f"Action failed: {event.worker.error}", severity="error")
        elif event.worker.group == "engine":
            self.notify(
                f"Auto-switch engine stopped: {event.worker.error}",
                severity="error",
            )

    # -- mutating actions (single-flight, captured, off-thread) ---------------

    def _start_action(self, label: str, fn, *, show_output: bool = False) -> None:
        if self.busy:
            self.notify("Another action is still running", severity="warning")
            return
        self.busy = True
        self.run_worker(
            partial(self._action_blocking, label, fn, show_output),
            thread=True,
            group="action",
            exit_on_error=False,
            name=label,
        )

    def _action_blocking(self, label: str, fn, show_output: bool) -> None:
        result = run_action(fn)
        self.call_from_thread(self._action_done, label, result, show_output)

    def _action_done(
        self, label: str, result: ActionResult, show_output: bool
    ) -> None:
        self.busy = False
        self.request_refresh()
        if not result.ok:
            self.push_screen(OutputModal(f"{label} — failed", result.output))
            return
        payload = result.payload or {}
        if "switched" in payload:
            if payload.get("switched"):
                to = payload.get("to") or {}
                target = to.get("email") or f"account {to.get('number')}"
                self.notify(f"Switched to {target}", title="Switch")
            else:
                reason = str(payload.get("reason") or "no switch performed")
                self.notify(reason, title="No switch", severity="warning")
            return
        if show_output and result.output.strip():
            self.push_screen(OutputModal(label, result.output))
        elif result.first_line:
            self.notify(result.first_line)

    # -- account operations ----------------------------------------------------

    def _account(self, number: str):
        """The account ``number`` on the machine on screen, or None."""
        snap = self.snapshot
        return next(
            (a for a in (snap.accounts if snap else ()) if a.number == number), None
        )

    def open_t3(self, number: str | None = None) -> None:
        """T3: set the highlighted account up as a provider, or change the
        automatic sync. On another machine's tab only the first applies,
        and it runs there."""
        acc = self._account(number) if number else None
        env = self.current_env
        if env is not None:
            if acc is None:
                self.notify(
                    f"T3 sync is set on the machine it runs on. Open cswap on {env.name}.",
                    timeout=6,
                )
            else:
                self.prepare_t3_account(acc.number)
            return
        if acc is None:
            self.action_t3_settings()
            return
        label = acc.alias or acc.email
        self.push_screen(
            ChoiceModal(
                "T3",
                [
                    ("prepare", f"Set up {label} as a provider in T3"),
                    ("sync", "Automatic sync of every account…"),
                ],
            ),
            lambda choice: (
                self.prepare_t3_account(acc.number) if choice == "prepare"
                else self.action_t3_settings() if choice == "sync"
                else None
            ),
        )

    def action_t3_settings(self) -> None:
        from claude_swap.settings import load_t3_settings
        from claude_swap.t3_sync import status
        settings = load_t3_settings(self.switcher.backup_dir)
        state = status(self.switcher)
        summary = f"Managed providers: {state.get('managedCount', 0)}"
        if state.get("lastError"):
            summary += f"\nLast sync error: {state['lastError']}"
        elif state.get("errors"):
            summary += f"\n{state['errors'][0]}"
        self.push_screen(T3SyncModal(settings.auto_sync, settings.settings_path, summary), self._on_t3_form)

    def _on_t3_form(self, form: T3SyncForm | None) -> None:
        if form is None:
            return

        def save():
            from claude_swap.settings import unset_setting
            from claude_swap.t3_sync import describe_report, sync_once
            if form.settings_path:
                set_setting(self.switcher.backup_dir, "t3.settingsPath", form.settings_path)
            else:
                unset_setting(self.switcher.backup_dir, "t3.settingsPath")
            set_setting(self.switcher.backup_dir, "t3.autoSync", str(form.enabled).lower())
            if form.enabled:
                print(describe_report(sync_once(self.switcher, force=True)))
            else:
                print("Automatic T3 sync is off. Existing providers were kept.")

        self._start_action("T3 account sync", save, show_output=True)

    def prepare_t3_account(self, number: str) -> None:
        env = self.current_env
        if env is not None:
            self._start_action(
                f"Set up account {number} in T3 on {env.name}",
                partial(self.remote_call, env, ["t3", "prepare", number]),
                show_output=True,
            )
            return

        def prepare():
            from claude_swap.t3 import prepare_provider, provider_setup_text
            print(provider_setup_text(prepare_provider(self.switcher, number)))

        self._start_action("Set up account in T3", prepare, show_output=True)

    def do_switch(self, number: str) -> None:
        env = self.current_env
        if env is not None:
            self._start_action(
                f"Switch {env.name} to account {number}",
                partial(self.remote_call, env, ["switch", number]),
            )
            return
        self._start_action(
            f"Switch to account {number}",
            partial(self.switcher.switch_to, number, json_output=True),
        )

    def action_switch_best(self) -> None:
        self._start_action(
            "Switch (best)",
            partial(self.switcher.switch, strategy="best", json_output=True),
        )

    def do_toggle_disabled(self, number: str) -> None:
        """Hold the account out of auto-rotation, or return it — reads its
        current state from the live snapshot to pick the direction."""
        acc = self._account(number)
        if acc is None:
            return
        target = not acc.disabled
        verb = "Disable" if target else "Enable"
        env = self.current_env
        if env is not None:
            self._start_action(
                f"{verb} account {number} on {env.name}",
                partial(self.remote_call, env, [verb.lower(), number]),
            )
            return
        self._start_action(
            f"{verb} account {number}",
            partial(self.switcher.set_account_disabled, number, target),
        )

    def confirm_remove(self, number: str, email: str) -> None:
        env = self.current_env
        where = env.name if env else "this machine"
        message = (f"Remove account {number} ({email}) from {where}?\n\n"
                   f"Its stored credentials and config backup are deleted from {where}.")
        self.push_screen(
            ConfirmModal(
                message,
                title="Remove account",
                yes_label="Remove",
            ),
            partial(self._on_remove_confirm, env, number),
        )

    def _on_remove_confirm(self, env, number: str, confirmed: bool | None) -> None:
        if not confirmed:
            return
        if env is not None:
            # `cswap remove` asks before it deletes; the answer is the
            # confirmation just given here.
            self._start_action(
                f"Remove account {number} from {env.name}",
                partial(self.remote_call, env, ["remove", number], input_text="y\n"),
            )
            return
        self._start_action(
            f"Remove account {number}",
            partial(self.switcher.remove_account, number, assume_yes=True),
        )

    def open_add(self) -> None:
        """Both ways to add an account, in one short list."""
        if self.current_env is not None:
            self.notify(
                f"To add an account to {self.view}, copy it there: go to this "
                "machine's tab, highlight it and press c.",
                timeout=7,
            )
            return
        self.push_screen(
            ChoiceModal(
                "Add an account",
                [
                    ("login", "The account Claude Code is signed in to now"),
                    ("token", "From a setup token or an API key…"),
                ],
                body="The first saves the login Claude Code holds right now. To add "
                     "a different account, sign in to it in Claude Code first "
                     "(claude /login), then come back here.",
            ),
            lambda choice: (
                self.add_current_login() if choice == "login"
                else self.action_add_token() if choice == "token"
                else None
            ),
        )

    def add_current_login(self) -> None:
        """Back up the login Claude Code holds now as a managed account (an
        account already managed has its stored credentials refreshed)."""
        self._start_action(
            "Add current login",
            partial(self.switcher.add_account),
            show_output=True,
        )

    def action_add_token(self) -> None:
        self.push_screen(AddTokenModal(), self._on_token_form)

    def _on_token_form(self, form: TokenForm | None) -> None:
        if form is None:
            return
        run = partial(
            self._start_action,
            "Add account from token",
            partial(
                self.switcher.add_account_from_token,
                token=form.token,
                email=form.email,
                slot=form.slot,
                assume_yes=True,
            ),
            show_output=True,
        )
        occupant = self._slot_occupant(form.slot)
        if occupant is not None:
            self.push_screen(
                ConfirmModal(
                    f"Slot {form.slot} is occupied by {occupant}. Overwrite?",
                    title="Overwrite slot",
                    yes_label="Overwrite",
                ),
                lambda confirmed: run() if confirmed else None,
            )
        else:
            run()

    def _slot_occupant(self, slot: int | None) -> str | None:
        if slot is None or self.snapshot is None:
            return None
        for acc in self.snapshot.accounts:
            if acc.number == str(slot):
                return acc.email
        return None

    # -- navigation -------------------------------------------------------------

    def action_refresh_full(self) -> None:
        self.request_refresh(full=True)
        self.notify("Refreshing usage…", timeout=2)

    def action_open_auto(self) -> None:
        if isinstance(self.screen, AutoScreen):
            return
        # Auto-switch runs here and moves this machine's login.
        self.set_view(None)
        self.push_screen(AutoScreen())

    def open_help(self) -> None:
        self.push_screen(OutputModal("Keys", HELP_TEXT))

    # -- options ------------------------------------------------------------

    def open_options(self) -> None:
        spec = SETTING_SPECS["autoswitch.threshold"]
        try:
            loaded = load_settings(self.switcher.backup_dir)
            model, threshold = loaded.model, loaded.threshold
        except Exception:
            model, threshold = "all", spec.default
        self.push_screen(
            OptionsModal(
                model, threshold, self._theme_name, threshold_range=(spec.lo, spec.hi)
            ),
            self._on_options_form,
        )

    def _on_options_form(self, form: OptionsForm | None) -> None:
        if form is None:
            return
        try:
            set_setting(self.switcher.backup_dir, "autoswitch.model", form.model)
            set_setting(
                self.switcher.backup_dir,
                "autoswitch.threshold",
                format_setting_value(form.threshold),
            )
        except Exception as exc:
            self.notify(f"Could not save the options: {exc}", severity="error")
            return
        # What the ★ and every bar's tick are drawn from.
        self.routing_models = counted_models(form.model)
        self.threshold_pct = form.threshold
        if form.theme != self._theme_name:
            self.apply_theme(form.theme)
        self.notify("Options saved. A running `cswap auto` reads them on its next start.")
        self.mutate_reactive(CswapApp.snapshot)  # redraw ★ and ticks with them

    # -- theme --------------------------------------------------------------

    def _resolved_theme(self) -> str:
        """Concrete 'dark'/'light' for the current setting; auto → detected → dark."""
        if self._theme_name == "auto":
            return self._detected or "dark"
        return self._theme_name

    def apply_theme(self, name: str) -> None:
        """Switch the live theme: TUI + captured printer output + persistence.

        ``name`` is the setting; ``auto`` resolves against the pre-driver
        detection (never re-probes mid-session)."""
        self._theme_name = name
        resolved = self._resolved_theme()
        self.theme = f"cswap-{resolved}"
        printer.set_theme(resolved)
        try:
            set_setting(self.switcher.backup_dir, "ui.theme", name)
        except Exception as exc:  # persistence is best-effort; never crash the UI
            self.notify(f"Could not save theme: {exc}", severity="warning")

    def action_toggle_theme(self) -> None:
        order = ("dark", "light", "auto")
        nxt = order[(order.index(self._theme_name) + 1) % len(order)]
        self.apply_theme(nxt)
        self.notify(f"Theme: {nxt}")
