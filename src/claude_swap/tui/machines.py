"""The app's machines half: which machine is on screen, reading another
machine's accounts over ssh, running an action there, and copying logins
between two machines.

``CswapApp`` mixes this in. The local snapshot keeps coming from the app's
own poll loop; while another machine is on screen, ``app.snapshot`` holds
that machine's accounts instead, read with ``cswap list --json`` over ssh
every ``REMOTE_POLL_S``. Every screen draws ``app.snapshot`` and so needs no
idea which machine it is looking at.
"""

from __future__ import annotations

import time
from functools import partial
from typing import TYPE_CHECKING, Callable, Sequence

from claude_swap import envs
from claude_swap.envs import LOCAL_NAME, EnvError, Environment
from claude_swap.models import AccountsSnapshot
from claude_swap.tui.dialogs import CopyForm, CopyModal, MachinesModal

if TYPE_CHECKING:
    from claude_swap.switcher import ClaudeAccountSwitcher


class MachinesMixin:
    """State and actions for more than one machine. The reactives it drives
    (``view``, ``remote_error``, ``machines_version``, ``snapshot``) are
    declared on the app class itself."""

    #: How often another machine's accounts are re-read while it is on screen.
    REMOTE_POLL_S = 15.0

    switcher: "ClaudeAccountSwitcher"

    def _init_machines(self) -> None:
        self.machines: list[Environment] = self._load_machines()
        self._local_snapshot: AccountsSnapshot | None = None
        self._remote_snapshots: dict[str, AccountsSnapshot] = {}
        self._remote_errors: dict[str, str] = {}
        self._remote_read_at: dict[str, float] = {}
        self._remote_reading: set[str] = set()

    def _load_machines(self) -> list[Environment]:
        try:
            return envs.load_environments(self.switcher.backup_dir)
        except Exception:
            return []

    # -- which machine is on screen -------------------------------------------

    @property
    def current_env(self) -> Environment | None:
        """The other machine on screen, or None while it is this one."""
        return next((env for env in self.machines if env.name == self.view), None)

    @property
    def view_name(self) -> str:
        return self.view or LOCAL_NAME

    def failed_machines(self) -> set[str]:
        """Machines whose last read failed (marked on the machine bar)."""
        return set(self._remote_errors)

    def set_view(self, name: str | None) -> None:
        """Put ``name``'s accounts on screen (None is this machine). What was
        last read from it shows at once; a fresh read follows."""
        if name is not None and not any(env.name == name for env in self.machines):
            name = None
        if name == self.view:
            return
        self.view = name
        if name is None:
            self.remote_error = ""
            self.snapshot = self._local_snapshot
        else:
            self.remote_error = self._remote_errors.get(name, "")
            self.snapshot = self._remote_snapshots.get(name)
        self.request_refresh()

    def reload_machines(self) -> None:
        """Re-read the machine list after it was edited."""
        self.machines = self._load_machines()
        names = {env.name for env in self.machines}
        for store in (self._remote_snapshots, self._remote_errors, self._remote_read_at):
            for gone in set(store) - names:
                del store[gone]
        if self.view is not None and self.view not in names:
            self.set_view(None)
        self.machines_version += 1

    # -- reading another machine ------------------------------------------------

    def _tick_remote(self, *, now: bool = False) -> bool:
        """Start a read of the machine on screen when one is due. False when
        this machine is on screen and the usual poll should run."""
        env = self.current_env
        if env is None:
            return False
        if env.name in self._remote_reading:
            return True
        last = self._remote_read_at.get(env.name)
        if not now and last is not None and time.time() - last < self.REMOTE_POLL_S:
            return True
        self._remote_reading.add(env.name)
        self.run_worker(
            partial(self._read_remote_blocking, env),
            thread=True,
            group="refresh-remote",
            exit_on_error=False,
            name=f"remote-refresh-{env.name}",
        )
        return True

    def _read_remote_blocking(self, env: Environment) -> None:
        snap: AccountsSnapshot | None = None
        error = ""
        try:
            snap = envs.remote_snapshot(env)
        except EnvError as exc:
            error = str(exc)
        except Exception as exc:  # never leave the machine stuck "reading"
            error = f"{type(exc).__name__}: {exc}"
        self.call_from_thread(self._apply_remote, env, snap, error)

    def _apply_remote(
        self, env: Environment, snap: AccountsSnapshot | None, error: str
    ) -> None:
        self._remote_reading.discard(env.name)
        if not any(known.name == env.name for known in self.machines):
            return  # removed while the read was running
        self._remote_read_at[env.name] = time.time()
        changed = (env.name in self._remote_errors) != bool(error)
        if snap is not None:
            self._remote_snapshots[env.name] = snap
            self._remote_errors.pop(env.name, None)
        else:
            self._remote_errors[env.name] = error
        if self.view == env.name:
            # A failed read keeps the last good list on screen, with a note.
            self.snapshot = self._remote_snapshots.get(env.name)
            self.remote_error = error
        if changed:
            self.machines_version += 1
        self._update_refresh_status()

    # -- running something on another machine -----------------------------------

    @staticmethod
    def remote_call(
        env: Environment, args: Sequence[str], *, input_text: str | None = None
    ) -> None:
        """Run ``cswap <args>`` on ``env`` and print what it said. Blocking:
        for use inside an action, which captures the output. Raises when the
        command fails there."""
        result = envs.run_remote(env, args, input_text=input_text)
        for line in (result.stdout + result.stderr).splitlines():
            if line.strip():
                print(line.rstrip())
        if result.returncode != 0:
            raise EnvError(f"{env.name}: {result.message}")

    # -- copying logins ------------------------------------------------------------

    def open_copy(
        self, numbers: Sequence[str], *, done: Callable[[], None] | None = None
    ) -> None:
        """Ask where the accounts ``numbers`` (on the machine on screen) go,
        then copy them. ``done`` runs once the copy has been started."""
        snap = self.snapshot
        if snap is None:
            return
        accounts = [acc for acc in snap.accounts if acc.number in set(numbers)]
        if not accounts:
            return
        source = self.current_env
        if source is None and not self.machines:
            self.notify(
                "Add the machine to copy to first.", title="No other machine", timeout=5
            )
            self.open_machines()
            return
        dest_names = None if source is not None else [env.name for env in self.machines]
        self.push_screen(
            CopyModal(accounts, self.view_name, dest_names),
            partial(self._on_copy_form, source, snap, [acc.number for acc in accounts], done),
        )

    def _on_copy_form(
        self,
        source: Environment | None,
        snap: AccountsSnapshot,
        numbers: list[str],
        done: Callable[[], None] | None,
        form: CopyForm | None,
    ) -> None:
        if form is None:
            return
        dest = None
        if source is None:
            dest = next((env for env in self.machines if env.name == form.dest), None)
            if dest is None:
                self.notify(f"{form.dest} is no longer a machine", severity="warning")
                return

        def copy() -> None:
            plan = envs.plan_copy(
                self.switcher, source=source, dest=dest,
                patterns=numbers, source_snapshot=snap,
            )
            count = len(plan.accounts)
            print(
                f"Copying {count} account{'' if count == 1 else 's'} "
                f"from {plan.source_name} to {plan.dest_name}"
            )
            envs.run_copy(self.switcher, plan, force=form.force)
            if dest is not None:
                # so its tab shows the new accounts the next time it opens
                self._remote_read_at.pop(dest.name, None)

        target = dest.name if dest else LOCAL_NAME
        self._start_action(f"Copy to {target}", copy, show_output=True)
        if done is not None:
            done()

    # -- machines dialog -------------------------------------------------------------

    def open_machines(self) -> None:
        self.push_screen(
            MachinesModal(self.switcher.backup_dir), lambda _result: self.reload_machines()
        )
