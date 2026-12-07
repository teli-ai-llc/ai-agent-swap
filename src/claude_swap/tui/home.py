"""The main screen: one row per account, on this machine or another one.

Everything is one key away and named in the footer; nothing sits in a menu.
The bar on top names the machines (this one, plus every machine added with
``cswap env add``); Tab moves between them and the table then shows that
machine's accounts. Marked accounts (Space) are what ``c`` copies to another
machine.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Input, Static

from claude_swap import oauth, recommend
from claude_swap.envs import LOCAL_NAME, account_matches, has_wildcard
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.tui.data import reset_countdown, sentinel_label
from claude_swap.tui.theme import Palette
from claude_swap.tui.widgets import account_card_text, best_pick, pick_reason

if TYPE_CHECKING:
    from claude_swap.tui.app import CswapApp

HELP_TEXT = """\
  ↑ ↓  j k     move                    enter   switch to the highlighted account
  /            search; a * is a wildcard (m*, *@gmail*); esc clears it
  a            add an account          x       remove the highlighted one
  d            leave the highlighted account out of auto-switch, or put it back
  t            T3: set this account up as a provider, or sync all of them

  tab          next machine            shift+tab   previous machine
  e            add, remove or test machines
  space        mark the highlighted account
  ctrl+a       mark every account shown (again to unmark)
  c            copy the marked accounts, or the highlighted one, to another
               machine; on another machine's tab, copy them to this one
  esc          clear the search, then the marks

  g            auto-switch: watch it work, go live, set when it moves on
  o            options: what auto-switch watches, when it moves on, theme
  f            refresh usage now       ctrl+t  next theme
  q            quit
"""


#: Narrower than this, the footer drops its padding so every key still fits.
FOOTER_ROOMY_WIDTH = 116


def visible_accounts(snap: AccountsSnapshot, search: str) -> list[AccountSnapshot]:
    """The accounts a search keeps. With a ``*`` the search is a wildcard
    over emails and aliases (``m*``, ``*@gmail*``), the same rule ``cswap
    send`` uses; without one it is found anywhere in the number, alias,
    email or organization."""
    query = search.strip()
    if not query:
        return list(snap.accounts)
    if has_wildcard(query):
        return [acc for acc in snap.accounts if account_matches(acc, query)]
    needle = query.casefold()
    return [
        acc for acc in snap.accounts
        if needle in " ".join((acc.number, acc.alias, acc.email, acc.org_name)).casefold()
    ]


def account_state(
    acc: AccountSnapshot,
    outlook: recommend.Outlook | None = None,
    now: float | None = None,
) -> str:
    if acc.usage.sentinel:
        return sentinel_label(acc.usage.sentinel)
    if not acc.switchable:
        return "Unavailable"
    if acc.disabled:
        return "Auto-switch off"
    if acc.usage.last_good is None:
        return "Usage unknown"
    now = time.time() if now is None else now
    if outlook is not None and outlook.headroom is not None and not outlook.usable:
        # Say why and when it is back rather than a bare "Ready" it is not.
        return recommend.reason(outlook, now)
    # An old reading is still the best we know; the usage cells' * says so.
    return "Ready" if acc.usage.fresh(now) else "Ready *"


def usage_cell(
    acc: AccountSnapshot, key: str, palette: Palette, now: float | None = None
) -> Text:
    """``47% · 2d 13h``: used, then the countdown to that window's reset.
    ``key`` is ``"seven_day"`` or a per-model limit's name (``"Fable"``).
    A window whose reset already passed reads 0% (recommend.py) until the
    next fetch confirms it."""
    now = time.time() if now is None else now
    last_good = None if acc.usage.sentinel else acc.usage.last_good
    projected, _ = recommend.project_resets(last_good, now)
    window = None
    if isinstance(projected, dict):
        window = (
            projected.get(key) if key == "seven_day"
            else oauth.scoped_window(projected, key)
        )
    pct = window.get("pct") if isinstance(window, dict) else None
    if not isinstance(pct, (int, float)):
        return Text("—", style=palette.muted)
    text = Text(
        f"{pct:.0f}%{' *' if not acc.usage.fresh(now) else ''}",
        style=palette.severity(pct),
    )
    countdown = reset_countdown(window, now)
    if countdown:
        text.append(f" · {countdown}", style=palette.muted)
    return text


class MachineBar(Static):
    """``cswap   this machine   teli   studio``: the machine on screen is
    highlighted, and a click picks one."""

    def __init__(self) -> None:
        super().__init__("", id="machine-bar", markup=False)
        # (first column, one past the last, machine name or None for this one)
        self._spans: list[tuple[int, int, str | None]] = []

    def show(
        self,
        names: list[str],
        view: str | None,
        failed: set[str],
        palette: Palette,
    ) -> None:
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("cswap", style=f"bold {palette.accent}")
        self._spans = []
        if not names:
            text.append("   e adds another machine  ·  ? lists every key", style=palette.muted)
            self.update(text)
            return
        text.append("   ")
        for name in (None, *names):
            label = f" {LOCAL_NAME if name is None else name}"
            label += " ⚠ " if name in failed else " "
            start = text.cell_len
            if name == view:
                text.append(label, style=f"bold reverse {palette.accent}")
            else:
                text.append(label, style=palette.muted)
            self._spans.append((start, text.cell_len, name))
            text.append(" ")
        text.append("  tab switches  ·  ? lists every key", style=palette.muted)
        self.update(text)

    def on_click(self, event: events.Click) -> None:
        offset = event.get_content_offset(self)
        if offset is None:
            return
        for start, end, name in self._spans:
            if start <= offset.x < end:
                self.app.set_view(name)  # type: ignore[attr-defined]
                return


class HomeScreen(Screen):
    BINDINGS = [
        # priority: outranks the table's own hidden enter binding, so the
        # footer can name what Enter does.
        Binding("enter", "activate", "Switch", priority=True),
        Binding("space", "mark", "Mark", key_display="␣"),
        Binding("c", "copy", "Copy"),
        Binding("a", "add", "Add"),
        Binding("x,delete", "remove", "Remove"),
        Binding("d", "toggle_auto", "Exclude"),
        Binding("g", "auto", "Auto-switch"),
        Binding("e", "machines", "Machines"),
        Binding("o", "options", "Options"),
        Binding("slash", "search", "Search"),
        Binding("question_mark", "help", "Keys"),
        Binding("q", "app.quit", "Quit"),
        # Named on the machine bar and under ?, to keep the footer short.
        Binding("t", "t3", "T3", show=False),
        Binding("tab", "next_machine", "Machine", show=False, priority=True),
        Binding("shift+tab", "previous_machine", show=False, priority=True),
        Binding("f", "app.refresh_full", "Refresh", show=False),
        Binding("escape", "back", "Back", show=False),
        Binding("ctrl+a", "mark_all", "Mark all", show=False),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
    ]

    app: "CswapApp"

    def __init__(self) -> None:
        super().__init__()
        self._visible: list[AccountSnapshot] = []
        self._selected_number: str | None = None
        self._row_keys: list[str] = []
        self._marked: set[str] = set()

    def compose(self) -> ComposeResult:
        yield MachineBar()
        yield Static("Loading accounts…", id="home-summary", markup=False)
        yield Input(
            placeholder="Search: a name, an email, a number, or a wildcard like m* or *@gmail*",
            id="account-search",
        )
        yield DataTable(id="account-table", cursor_type="row", zebra_stripes=True,
                        cursor_foreground_priority="css", cursor_background_priority="css")
        yield Static("", id="home-empty", markup=False)
        with VerticalScroll(id="account-detail-scroll"):
            yield Static("", id="account-detail", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_column("Account", key="account")
        for key, name, width in (
            ("model", f"{oauth.PRIMARY_MODEL} used · resets", 19),
            ("week", "7d used · resets", 16),
            ("status", "Status", 30),
        ):
            table.add_column(name, width=width, key=key)
        self.query_one("#account-search").display = False
        self.watch(self.app, "snapshot", self._on_snapshot)
        self.watch(self.app, "refresh_status", lambda _: self._update_summary())
        self.watch(self.app, "remote_error", lambda _: self._on_snapshot(self.app.snapshot))
        self.watch(self.app, "theme", lambda _: self._repaint())
        self.watch(self.app, "view", self._on_view)
        self.watch(self.app, "machines_version", lambda _: self._update_bar())
        table.focus()
        self.call_after_refresh(table.focus)

    def on_resize(self, event: events.Resize) -> None:
        # The footer names twelve keys: drop its padding where they would
        # not all fit, and let the widest table column follow the width.
        self.query_one(Footer).compact = event.size.width < FOOTER_ROOMY_WIDTH
        self._update_detail()

    # -- machines -------------------------------------------------------------

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action in ("next_machine", "previous_machine") and not self.app.machines:
            return False  # one machine: Tab keeps its usual meaning
        return True

    def _update_bar(self) -> None:
        self.query_one(MachineBar).show(
            [env.name for env in self.app.machines],
            self.app.view,
            self.app.failed_machines(),
            Palette.from_theme(self.app.current_theme),
        )
        self.refresh_bindings()

    def _on_view(self, _view: str | None) -> None:
        """Another machine's accounts are a different list: nothing chosen
        on the last one carries over."""
        self._marked.clear()
        self._selected_number = None
        search = self.query_one(Input)
        if search.value:
            search.value = ""
        search.display = False
        self.query_one(DataTable).focus()
        self._update_bar()
        self._on_snapshot(self.app.snapshot)

    def _step_machine(self, step: int) -> None:
        names: list[str | None] = [None, *(env.name for env in self.app.machines)]
        current = names.index(self.app.view) if self.app.view in names else 0
        self.app.set_view(names[(current + step) % len(names)])

    def action_next_machine(self) -> None:
        self._step_machine(1)

    def action_previous_machine(self) -> None:
        self._step_machine(-1)

    # -- drawing --------------------------------------------------------------

    def _repaint(self) -> None:
        self._update_bar()
        self._on_snapshot(self.app.snapshot)

    def _update_summary(self) -> None:
        summary = self.query_one("#home-summary", Static)
        snap = self.app.snapshot
        where = self.app.view
        if snap is None:
            summary.update(f"Connecting to {where}…" if where else "Loading accounts…")
            return
        active = next((acc for acc in snap.accounts if acc.is_active), None)
        count = len(snap.accounts)
        line = f"{count} account{'' if count == 1 else 's'}"
        if where:
            line += f" on {where}"
        line += f" · In use: {(active.alias or active.email) if active else 'none of them'}"
        if self._marked:
            line += f" · {len(self._marked)} marked"
        if self.app.refresh_status:
            line += f" · {self.app.refresh_status}"
        now = time.time()
        picked, outlooks = best_pick(self.app, snap, now)
        pick = next((acc for acc in snap.accounts if acc.number == picked), None)
        if self.app.remote_error:
            line += f"\n⚠ {where} did not answer: {self.app.remote_error}"
        elif pick is not None:
            line += (
                f"\n★ Best pick: {pick.alias or pick.email}"
                f" — {pick_reason(picked, outlooks, now)}"
            )
            if pick.is_active:
                line += " (in use now)"
        summary.update(line)

    def _empty_text(self, snap: AccountsSnapshot | None) -> str:
        where = self.app.view
        if snap is None:
            if self.app.remote_error:
                return (
                    f"Could not reach {where}: {self.app.remote_error}\n"
                    "Press e to test or change the machine, f to try again."
                )
            return f"Reading the accounts on {where}…" if where else ""
        if self.query_one(Input).value.strip():
            return "No account matches this search. Esc clears it."
        if where:
            return f"No accounts on {where} yet. Copy some there from this machine with c."
        return "No accounts yet. Press a to add one."

    def _on_snapshot(self, snap: AccountsSnapshot | None) -> None:
        table = self.query_one(DataTable)
        self._visible = visible_accounts(snap, self.query_one(Input).value) if snap else []
        keys = [acc.number for acc in self._visible]
        self._marked &= {acc.number for acc in snap.accounts} if snap else set()
        selected = self._selected_number
        rebuild = keys != self._row_keys
        if rebuild:
            table.clear()
            self._row_keys = keys
        palette = Palette.from_theme(self.app.current_theme)
        now = time.time()
        picked, outlooks = best_pick(self.app, snap, now)
        for acc in self._visible:
            cells = (
                self._name_cell(acc, palette),
                usage_cell(acc, oauth.PRIMARY_MODEL, palette, now),
                usage_cell(acc, "seven_day", palette, now),
                Text("★ Best pick", style=f"bold {palette.sev_ok}")
                if acc.number == picked
                else Text(account_state(acc, outlooks.get(acc.number), now)),
            )
            if rebuild:
                table.add_row(*cells, key=acc.number)
            else:
                for column, value in zip(table.columns, cells):
                    table.update_cell(acc.number, column, value, update_width=True)
        if keys:
            if selected not in keys:
                selected = snap.active_number if snap.active_number in keys else keys[0]
            table.move_cursor(row=keys.index(selected))
            self._selected_number = selected
        else:
            self._selected_number = None
        empty = self.query_one("#home-empty", Static)
        empty.display = not keys
        empty.update(self._empty_text(snap))
        self._update_summary()
        self._update_detail()

    def _name_cell(self, acc: AccountSnapshot, palette: Palette) -> Text:
        marked = acc.number in self._marked
        text = Text()
        text.append(
            "✓" if marked else ("●" if acc.is_active else " "),
            style=f"bold {palette.sev_ok}" if marked else palette.accent,
        )
        style = palette.accent if acc.is_active else palette.foreground
        text.append(f" {acc.number:>2}  {acc.alias or acc.email}", style=style)
        if acc.alias:
            text.append(f" · {acc.email}", style=palette.muted)
        return text

    def _selected(self) -> AccountSnapshot | None:
        return next((acc for acc in self._visible if acc.number == self._selected_number), None)

    def _update_detail(self) -> None:
        acc = self._selected()
        scroll = self.query_one("#account-detail-scroll")
        scroll.display = acc is not None
        detail = self.query_one("#account-detail", Static)
        if acc is None:
            detail.update("")
            return
        now = time.time()
        picked, outlooks = best_pick(self.app, self.app.snapshot, now)
        palette = Palette.from_theme(self.app.current_theme)
        text = account_card_text(
            acc, max(30, self.size.width - 8), threshold=self.app.threshold_pct,
            palette=palette, now=now,
            pick=pick_reason(picked, outlooks, now) if acc.number == picked else None,
        )
        if acc.number == picked:
            text.append(f"\n    ★ {pick_reason(picked, outlooks, now)}", style=palette.sev_ok)
        # What the marks on each bar mean.
        text.append("\n    ")
        text.append("│", style=f"bold {palette.foreground}")
        text.append(" time gone in the week (fill past it = ahead of pace)   ", style=palette.muted)
        text.append("┃", style=palette.sev_warn)
        text.append(" where auto-switch moves on", style=palette.muted)
        detail.update(text)

    # -- table and search events ----------------------------------------------

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self._selected_number = str(event.row_key.value)
        self._update_detail()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        # A click on the highlighted row (Enter is the priority binding).
        self._selected_number = str(event.row_key.value)
        self._switch()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "account-search":
            self._on_snapshot(self.app.snapshot)

    def action_search(self) -> None:
        search = self.query_one(Input)
        search.display = True
        search.focus()

    def action_back(self) -> None:
        """Esc undoes one thing at a time: the search, then the marks."""
        search = self.query_one(Input)
        table = self.query_one(DataTable)
        if search.display:
            search.value = ""
            search.display = False
            table.focus()
        elif self._marked:
            self._marked.clear()
            self._on_snapshot(self.app.snapshot)
        else:
            table.focus()

    def action_cursor_down(self) -> None:
        self.query_one(DataTable).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one(DataTable).action_cursor_up()

    # -- account actions --------------------------------------------------------

    def _switch(self) -> None:
        acc = self._selected()
        if acc:
            self.app.do_switch(acc.number)

    def action_activate(self) -> None:
        search = self.query_one(Input)
        if search.has_focus:
            # Enter in the search keeps the filter and returns to the list.
            if not search.value.strip():
                search.display = False
            self.query_one(DataTable).focus()
            return
        self._switch()

    def action_toggle_auto(self) -> None:
        acc = self._selected()
        if acc:
            self.app.do_toggle_disabled(acc.number)

    def action_remove(self) -> None:
        acc = self._selected()
        if acc:
            self.app.confirm_remove(acc.number, acc.email)

    def action_add(self) -> None:
        self.app.open_add()

    def action_t3(self) -> None:
        acc = self._selected()
        self.app.open_t3(acc.number if acc and acc.kind != "api_key" else None)

    def action_auto(self) -> None:
        self.app.action_open_auto()

    def action_machines(self) -> None:
        self.app.open_machines()

    def action_options(self) -> None:
        self.app.open_options()

    def action_help(self) -> None:
        self.app.open_help()

    # -- marks and copying ------------------------------------------------------

    def action_mark(self) -> None:
        acc = self._selected()
        if acc is None:
            return
        self._marked.symmetric_difference_update({acc.number})
        self._on_snapshot(self.app.snapshot)
        self.query_one(DataTable).action_cursor_down()

    def action_mark_all(self) -> None:
        shown = {acc.number for acc in self._visible}
        if shown and shown <= self._marked:
            self._marked -= shown
        else:
            self._marked |= shown
        self._on_snapshot(self.app.snapshot)

    def action_copy(self) -> None:
        snap = self.app.snapshot
        if snap is None:
            return
        numbers = [acc.number for acc in snap.accounts if acc.number in self._marked]
        if not numbers:
            acc = self._selected()
            if acc is None:
                return
            numbers = [acc.number]
        self.app.open_copy(numbers, done=self._copy_started)

    def _copy_started(self) -> None:
        self._marked.clear()
        self._on_snapshot(self.app.snapshot)
