"""The main screen: accounts, marks, machines, copying, and its dialogs."""

from __future__ import annotations

import json
import time

import pytest
from textual.widgets import Button, Checkbox, DataTable, Input, RadioSet, Static

from claude_swap import envs
from claude_swap.envs import EnvError, Environment, add_environment, load_environments
from claude_swap.models import AccountsSnapshot
from claude_swap.settings import load_settings, load_ui_settings
from claude_swap.tui.app import CswapApp
from claude_swap.tui.dialogs import (
    ChoiceModal,
    CopyModal,
    MachineItem,
    MachinesModal,
    OptionsModal,
)
from claude_swap.tui.home import HomeScreen, MachineBar, visible_accounts
from claude_swap.tui.modals import ConfirmModal, OutputModal
from tests.test_tui import FakeSwitcher, make_account, settle

TELI = Environment("teli", "teli")
SIZE = (120, 34)


def roster():
    return [
        make_account(1, active=True, alias="personal"),
        make_account(2, alias="work", email="mahdi@teli.ai"),
        make_account(3, alias="team", email="mahaude@teli.ai"),
        make_account(4, email="someone@gmail.com"),
    ]


def remote_roster():
    return AccountsSnapshot(
        "7",
        (
            make_account(7, active=True, email="server@teli.ai"),
            make_account(9, email="mahdi@teli.ai"),
        ),
        time.time(),
    )


class Remote:
    """Stands in for the other machine: what ``cswap`` would do over ssh."""

    def __init__(self, monkeypatch, snapshot=None, error: str | None = None):
        self.snapshot = snapshot or remote_roster()
        self.error = error
        self.reads = 0
        self.calls: list[tuple] = []
        self.copies: list[dict] = []
        monkeypatch.setattr(envs, "remote_snapshot", self._read)
        monkeypatch.setattr(envs, "run_remote", self._run)
        monkeypatch.setattr(envs, "run_copy", self._copy)
        monkeypatch.setattr(envs, "check_environment", lambda env, **kw: "cswap 9.9.9")

    def _read(self, env, **kw):
        self.reads += 1
        if self.error:
            raise EnvError(self.error)
        return self.snapshot

    def _run(self, env, args, *, input_text=None, **kw):
        self.calls.append((env.name, list(args), input_text))
        return envs.RemoteResult(0, "done there\n", "")

    def _copy(self, switcher, plan, *, force=False, **kw):
        self.copies.append(
            {
                "source": plan.source_name,
                "dest": plan.dest_name,
                "numbers": [acc.number for acc in plan.accounts],
                "force": force,
            }
        )
        print("Imported 1 account")


def app_with(tmp_path, accounts=None, machines=("teli",)):
    for host in machines:
        add_environment(tmp_path, host)
    fake = FakeSwitcher(roster() if accounts is None else accounts, tmp_path)
    return CswapApp(fake), fake


def names(table: DataTable) -> list[str]:
    return [str(table.get_cell_at((row, 0))) for row in range(table.row_count)]


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def test_search_without_a_star_finds_text_anywhere():
    snap = AccountsSnapshot("1", tuple(roster()), time.time())
    assert [a.number for a in visible_accounts(snap, "")] == ["1", "2", "3", "4"]
    assert [a.number for a in visible_accounts(snap, " WORK ")] == ["2"]
    assert [a.number for a in visible_accounts(snap, "teli")] == ["2", "3"]
    assert visible_accounts(snap, "nobody") == []


def test_search_with_a_star_is_the_copy_commands_wildcard():
    snap = AccountsSnapshot("1", tuple(roster()), time.time())
    assert [a.number for a in visible_accounts(snap, "m*")] == ["2", "3"]
    assert [a.number for a in visible_accounts(snap, "*@gmail*")] == ["4"]
    assert [a.number for a in visible_accounts(snap, "m*.ai")] == ["2", "3"]
    assert [a.number for a in visible_accounts(snap, "w*")] == ["2"]  # the alias "work"
    assert visible_accounts(snap, "z*") == []


# ---------------------------------------------------------------------------
# One machine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_opens_on_the_account_table_with_the_keys_in_the_footer(tmp_path):
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert isinstance(app.screen, HomeScreen)
        table = app.screen.query_one(DataTable)
        assert table.row_count == 4 and table.has_focus
        shown = {
            active.binding.description
            for active in app.screen.active_bindings.values()
            if active.binding.show and active.enabled
        }
        assert {"Switch", "Mark", "Copy", "Add", "Remove", "Machines", "Options", "Keys"} <= shown
        assert "Machine" not in shown  # Tab is not a machine switch with one machine
        bar = app.screen.query_one(MachineBar).render().plain
        assert "e adds another machine" in bar and "?" in bar


@pytest.mark.asyncio
async def test_enter_switches_and_the_detail_follows_the_cursor(tmp_path):
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("down")
        detail = app.screen.query_one("#account-detail", Static).render().plain
        assert "mahdi@teli.ai" in detail
        await pilot.press("enter")
        await settle(pilot)
        assert ("switch_to", "2") in fake.calls
        assert isinstance(app.screen, HomeScreen)


@pytest.mark.asyncio
async def test_search_filters_and_esc_clears_it(tmp_path):
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        table = app.screen.query_one(DataTable)
        search = app.screen.query_one(Input)
        assert not search.display
        await pilot.press("slash")
        assert search.display and search.has_focus
        await pilot.press("m", "*")
        assert table.row_count == 2
        await pilot.press("enter")  # keep the filter, back to the list
        assert table.has_focus and table.row_count == 2
        assert not any(call[0] == "switch_to" for call in fake.calls)
        await pilot.press("slash", "z", "z")
        assert table.row_count == 0
        assert "No account matches" in app.screen.query_one("#home-empty", Static).render().plain
        await pilot.press("escape")
        assert table.row_count == 4 and table.has_focus and not search.display


@pytest.mark.asyncio
async def test_d_toggles_auto_switch_and_x_removes_after_a_confirmation(tmp_path):
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("down", "d")
        await settle(pilot)
        assert ("set_disabled", "2", True) in fake.calls
        await pilot.press("x")
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("n")
        assert not any(call[0] == "remove" for call in fake.calls)
        await pilot.press("delete", "y")
        await settle(pilot)
        assert ("remove", "2", True) in fake.calls
        assert app.screen.query_one(DataTable).row_count == 3


@pytest.mark.asyncio
async def test_a_offers_both_ways_to_add(tmp_path):
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("a")
        assert isinstance(app.screen, ChoiceModal)
        await pilot.press("enter")  # the first: the current Claude Code login
        await settle(pilot)
        assert any(call[0] == "add" for call in fake.calls)


@pytest.mark.asyncio
async def test_question_mark_lists_the_keys(tmp_path):
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("question_mark")
        assert isinstance(app.screen, OutputModal)
        await pilot.press("escape")
        assert isinstance(app.screen, HomeScreen)


@pytest.mark.asyncio
async def test_selection_survives_reordering_and_removal(tmp_path):
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("down", "down")
        assert app.screen._selected_number == "3"
        fake._accounts.reverse()
        app.request_refresh()
        await settle(pilot)
        assert app.screen._selected_number == "3"
        fake._accounts = [a for a in fake._accounts if a.number != "3"]
        app.request_refresh()
        await settle(pilot)
        assert app.screen._selected_number == "1"


@pytest.mark.asyncio
async def test_a_hundred_accounts_keep_the_detail_on_screen(tmp_path):
    accounts = [make_account(n, active=n == 1) for n in range(1, 101)]
    app, fake = app_with(tmp_path, accounts, machines=())
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        table = app.screen.query_one(DataTable)
        detail = app.screen.query_one("#account-detail-scroll")
        assert table.row_count == 100
        assert table.region.bottom <= detail.region.y
        assert detail.region.bottom < 32


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_options_save_the_model_choice_the_threshold_and_the_theme(tmp_path):
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("o")
        modal = app.screen
        assert isinstance(modal, OptionsModal)
        assert modal.query_one("#opt-model", RadioSet).pressed_index == 0  # all models
        modal.query_one("#opt-model", RadioSet).query("RadioButton").last().value = True
        modal.query_one("#opt-threshold", Input).value = "80"
        modal.query_one("#opt-theme", RadioSet).query("RadioButton").first().value = True
        await pilot.pause()
        modal.query_one("#save", Button).press()
        await settle(pilot)
        assert isinstance(app.screen, HomeScreen)
        saved = load_settings(tmp_path)
        assert saved.model == "fable" and saved.threshold == 80.0
        assert load_ui_settings(tmp_path).theme == "dark"
        assert app.threshold_pct == 80.0


@pytest.mark.asyncio
async def test_options_refuse_a_threshold_out_of_range(tmp_path):
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("o")
        modal = app.screen
        modal.query_one("#opt-threshold", Input).value = "250"
        modal.query_one("#save", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, OptionsModal)
        assert "must be a number" in modal.query_one("#form-error", Static).render().plain


# ---------------------------------------------------------------------------
# More than one machine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tab_shows_the_other_machines_accounts_and_back(tmp_path, monkeypatch):
    remote = Remote(monkeypatch)
    app, fake = app_with(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        table = app.screen.query_one(DataTable)
        bar = app.screen.query_one(MachineBar)
        assert "this machine" in bar.render().plain and "teli" in bar.render().plain
        await pilot.press("tab")
        await settle(pilot)
        assert app.view == "teli" and remote.reads == 1
        assert table.row_count == 2 and "server@teli.ai" in names(table)[0]
        assert "on teli" in app.screen.query_one("#home-summary", Static).render().plain
        await pilot.press("tab")
        await settle(pilot)
        assert app.view is None and table.row_count == 4


@pytest.mark.asyncio
async def test_actions_on_another_machine_run_there(tmp_path, monkeypatch):
    remote = Remote(monkeypatch)
    app, fake = app_with(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("tab")
        await settle(pilot)
        await pilot.press("down", "enter")
        await settle(pilot)
        assert ("teli", ["switch", "9"], None) in remote.calls
        assert not any(call[0] == "switch_to" for call in fake.calls)
        await pilot.press("d")
        await settle(pilot)
        assert ("teli", ["disable", "9"], None) in remote.calls
        await pilot.press("x", "y")
        await settle(pilot)
        assert any(call[:2] == ("teli", ["remove", "9"]) for call in remote.calls)
        assert not any(call[0] == "remove" for call in fake.calls)


@pytest.mark.asyncio
async def test_an_unreachable_machine_says_so_and_stays_usable(tmp_path, monkeypatch):
    remote = Remote(monkeypatch, error="could not list accounts on teli: connection refused")
    app, fake = app_with(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("tab")
        await settle(pilot)
        empty = app.screen.query_one("#home-empty", Static).render().plain
        assert "Could not reach teli" in empty and "connection refused" in empty
        assert "⚠" in app.screen.query_one(MachineBar).render().plain
        await pilot.press("enter", "space", "c", "d", "x")  # nothing to act on
        await settle(pilot)
        assert isinstance(app.screen, HomeScreen) and not remote.calls
        await pilot.press("shift+tab")
        await settle(pilot)
        assert app.view is None and app.screen.query_one(DataTable).row_count == 4


@pytest.mark.asyncio
async def test_copy_the_marked_accounts_to_the_other_machine(tmp_path, monkeypatch):
    remote = Remote(monkeypatch)
    app, fake = app_with(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("down", "space", "space")  # marks 2 and 3
        assert app.screen._marked == {"2", "3"}
        assert "2 marked" in app.screen.query_one("#home-summary", Static).render().plain
        assert names(app.screen.query_one(DataTable))[1].startswith("✓")
        await pilot.press("c")
        modal = app.screen
        assert isinstance(modal, CopyModal)
        assert "this machine to teli" in modal.query_one("#copy-route", Static).render().plain
        modal.query_one("#copy-force", Checkbox).value = True
        await pilot.press("y")
        await settle(pilot)
        assert remote.copies == [
            {"source": "this machine", "dest": "teli", "numbers": ["2", "3"], "force": True}
        ]
        assert isinstance(app.screen, OutputModal)  # the other machine's report
        await pilot.press("escape")
        assert app.screen._marked == set()


@pytest.mark.asyncio
async def test_copy_with_nothing_marked_takes_the_highlighted_account(tmp_path, monkeypatch):
    remote = Remote(monkeypatch)
    app, fake = app_with(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("down", "down", "c", "y")
        await settle(pilot)
        assert remote.copies[0]["numbers"] == ["3"] and remote.copies[0]["force"] is False


@pytest.mark.asyncio
async def test_copy_from_the_other_machine_comes_here(tmp_path, monkeypatch):
    remote = Remote(monkeypatch)
    app, fake = app_with(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("tab")
        await settle(pilot)
        await pilot.press("ctrl+a", "c")
        modal = app.screen
        assert isinstance(modal, CopyModal)
        assert "teli to this machine" in modal.query_one("#copy-route", Static).render().plain
        await pilot.press("y")
        await settle(pilot)
        assert remote.copies == [
            {"source": "teli", "dest": "this machine", "numbers": ["7", "9"], "force": False}
        ]


@pytest.mark.asyncio
async def test_copy_asks_which_machine_when_there_are_several(tmp_path, monkeypatch):
    remote = Remote(monkeypatch)
    app, fake = app_with(tmp_path, machines=("teli", "studio"))
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("c")
        modal = app.screen
        assert isinstance(modal, CopyModal)
        modal.query_one("#copy-dest", RadioSet).query("RadioButton").last().value = True
        await pilot.pause()
        await pilot.press("y")
        await settle(pilot)
        assert remote.copies[0]["dest"] == "studio"


@pytest.mark.asyncio
async def test_copy_with_no_other_machine_opens_the_machines_dialog(tmp_path, monkeypatch):
    Remote(monkeypatch)
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("c")
        await settle(pilot)
        assert isinstance(app.screen, MachinesModal)


@pytest.mark.asyncio
async def test_marks_do_not_follow_to_another_machine(tmp_path, monkeypatch):
    Remote(monkeypatch)
    app, fake = app_with(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("space")
        assert app.screen._marked == {"1"}
        await pilot.press("tab")
        await settle(pilot)
        assert app.screen._marked == set()


# ---------------------------------------------------------------------------
# The machines dialog
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_add_test_and_remove_a_machine(tmp_path, monkeypatch):
    Remote(monkeypatch)
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("e")
        modal = app.screen
        assert isinstance(modal, MachinesModal)
        assert "No machines yet" in modal.query_one("#machine-empty", Static).render().plain
        modal.query_one("#machine-host", Input).value = "me@10.0.0.7"
        modal.query_one("#machine-name", Input).value = "studio"
        await pilot.press("enter")
        await settle(pilot)
        assert load_environments(tmp_path) == [Environment("studio", "me@10.0.0.7")]
        item = modal.query_one(MachineItem)
        assert "✓ cswap 9.9.9" in item.query_one(Static).render().plain
        await pilot.press("escape")
        await settle(pilot)
        assert [env.name for env in app.machines] == ["studio"]
        assert "studio" in app.screen.query_one(MachineBar).render().plain

        await pilot.press("e")
        await settle(pilot)
        app.screen.query_one("#remove", Button).press()
        await settle(pilot)
        assert load_environments(tmp_path) == []
        await pilot.press("escape")
        await settle(pilot)
        assert app.machines == []


@pytest.mark.asyncio
async def test_a_bad_host_is_refused_with_the_reason(tmp_path, monkeypatch):
    Remote(monkeypatch)
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("e")
        modal = app.screen
        modal.query_one("#machine-host", Input).value = "-oProxyCommand=evil"
        await pilot.press("enter")
        await pilot.pause()
        assert modal.query_one("#form-error", Static).render().plain
        assert load_environments(tmp_path) == []


@pytest.mark.asyncio
async def test_removing_the_machine_on_screen_returns_to_this_one(tmp_path, monkeypatch):
    Remote(monkeypatch)
    app, fake = app_with(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("tab")
        await settle(pilot)
        assert app.view == "teli"
        await pilot.press("e")
        await settle(pilot)
        app.screen.query_one("#remove", Button).press()
        await settle(pilot)
        await pilot.press("escape")
        await settle(pilot)
        assert app.view is None and app.screen.query_one(DataTable).row_count == 4


def test_settings_file_is_plain_json(tmp_path):
    add_environment(tmp_path, "teli")
    stored = json.loads((tmp_path / envs.ENVIRONMENTS_FILE).read_text())
    assert stored["environments"] == [{"name": "teli", "host": "teli"}]


# ---------------------------------------------------------------------------
# The table's cells
# ---------------------------------------------------------------------------


def _usage_entry(pct5, pct7, hours7, *, age=0.0):
    from datetime import datetime, timezone

    from claude_swap.usage_store import UsageEntry

    now = time.time()
    reset = datetime.fromtimestamp(now + hours7 * 3600, tz=timezone.utc).isoformat()
    usage = {"five_hour": {"pct": pct5}, "seven_day": {"pct": pct7, "resets_at": reset}}
    return UsageEntry(last_good=usage, fetched_at=now - age, age_s=age)


@pytest.mark.asyncio
async def test_table_shows_the_fable_and_seven_day_limits_only(tmp_path):
    """The 5-hour limit is gone: the usage columns are Fable, then 7d."""
    from tests.test_tui import make_entry

    fake = FakeSwitcher(
        [
            make_account(1, active=True, entry=make_entry(33.0, 18.0, fable=42.0)),
            make_account(2, entry=make_entry(33.0, 61.0)),  # reports no Fable limit
        ],
        tmp_path,
    )
    app = CswapApp(fake)
    async with app.run_test(size=(132, 36)) as pilot:
        await settle(pilot)
        table = app.screen.query_one(DataTable)
        labels = [column.label.plain for column in table.columns.values()]
        assert labels == [
            "Account", "Fable used · resets", "7d used · resets", "Status",
        ]
        # every header fits its column: nothing is cut off
        assert all(
            len(column.label.plain) <= column.width for column in table.columns.values()
        )
        first = [str(getattr(cell, "plain", cell)) for cell in table.get_row("1")]
        assert first[1].startswith("42% · ") and first[2].startswith("18% · ")
        second = [str(getattr(cell, "plain", cell)) for cell in table.get_row("2")]
        assert second[1] == "—" and second[2].startswith("61% · ")
        # the old reading's 5-hour 33% is nowhere on screen
        assert not any("33%" in cell for cell in first + second)


def test_status_says_why_and_when_a_blocked_account_is_back():
    from claude_swap import recommend
    from claude_swap.tui.home import account_state

    now = time.time()
    blocked = make_account(3, entry=_usage_entry(0, 95, 29.5))
    outlook = recommend.outlook(blocked.usage.last_good, (), now)
    assert account_state(blocked, outlook, now) == "7d limit · back in 1d 5h"
    stale = make_account(4, entry=_usage_entry(0, 10, 100, age=900))
    outlook = recommend.outlook(stale.usage.last_good, (), now)
    assert account_state(stale, outlook, now) == "Ready *"


def test_best_pick_marks_the_most_perishable_account():
    from claude_swap.tui.widgets import best_pick

    snap = AccountsSnapshot(
        active_number="1",
        accounts=(
            make_account(1, active=True, entry=_usage_entry(0, 0, 160)),
            make_account(2, entry=_usage_entry(0, 60, 8)),
        ),
        taken_at=time.time(),
    )
    app = type("App", (), {"routing_models": ()})()
    assert best_pick(app, snap, time.time())[0] == "2"


def test_the_star_never_changes_a_cards_height():
    """The macOS panel sizes itself on a fixed card height."""
    from claude_swap.tui.widgets import account_card_text

    acc = make_account(2, active=True, entry=_usage_entry(10, 10, 100))
    for width in (60, 102, 140):
        plain = account_card_text(acc, width).plain
        starred = account_card_text(acc, width, pick="reason").plain
        assert starred.count("\n") == plain.count("\n")
        assert starred.startswith("★ 2 ")


@pytest.mark.asyncio
async def test_delete_in_search_edits_text_without_removing_an_account(tmp_path):
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        await pilot.press("slash", "w", "o", "r", "k", "home", "delete")
        assert isinstance(app.screen, HomeScreen)
        assert app.screen.query_one(Input).value == "ork"
        assert not any(call[0] == "remove" for call in fake.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(80, 24), (60, 20)])
async def test_a_small_terminal_remains_usable(tmp_path, size):
    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=size) as pilot:
        await settle(pilot)
        assert app.screen.query_one(DataTable).region.height >= 3
        await pilot.press("down", "enter")
        await settle(pilot)
        assert ("switch_to", "2") in fake.calls


@pytest.mark.asyncio
async def test_the_footer_tightens_before_keys_fall_off_it(tmp_path):
    from textual.widgets import Footer

    app, fake = app_with(tmp_path, machines=())
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        assert app.screen.query_one(Footer).compact is True
        await pilot.resize_terminal(140, 30)
        await pilot.pause()
        assert app.screen.query_one(Footer).compact is False
