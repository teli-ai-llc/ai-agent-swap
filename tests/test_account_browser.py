"""Account browser workflows, including large rosters and search."""

import time

import pytest
from textual.widgets import DataTable, Input, ListView, Static

from claude_swap.models import AccountsSnapshot
from claude_swap.tui.app import CswapApp
from claude_swap.tui.browser import BrowserDashboardScreen, visible_accounts
from claude_swap.tui.widgets import MenuItem
from claude_swap.tui.modals import ConfirmModal
from tests.test_tui import FakeSwitcher, make_account, settle


def roster():
    return [
        make_account(1, active=True, alias="personal"),
        make_account(2, alias="work"),
        make_account(3, alias="team"),
        make_account(4),
    ]


def test_search_matches_alias_email_and_number():
    snap = AccountsSnapshot("1", tuple(roster()), time.time())
    assert [a.number for a in visible_accounts(snap, "")] == ["1", "2", "3", "4"]
    assert [a.number for a in visible_accounts(snap, " WORK ")] == ["2"]
    assert visible_accounts(snap, "nobody") == []


@pytest.mark.asyncio
async def test_large_roster_keeps_details_and_navigation_visible(tmp_path):
    fake = FakeSwitcher([make_account(n, active=n == 1) for n in range(1, 101)], tmp_path)
    app = CswapApp(fake)
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        assert isinstance(app.screen, BrowserDashboardScreen)
        table = app.screen.query_one(DataTable)
        assert table.row_count == 100
        assert table.region.bottom <= app.screen.query_one("#account-detail-scroll").region.y
        assert app.screen.query_one("#account-detail-scroll").region.bottom < 32
        assert table.has_focus
        await pilot.press("down", "enter")
        await settle(pilot)
        assert ("switch_to", "2") in fake.calls
        assert isinstance(app.screen, BrowserDashboardScreen)


@pytest.mark.asyncio
async def test_search_and_empty_results(tmp_path):
    app = CswapApp(FakeSwitcher(roster(), tmp_path))
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        table = app.screen.query_one(DataTable)
        assert table.row_count == 4
        await pilot.press("/")
        await pilot.press("t", "e", "a", "m")
        assert app.screen.query_one(Input).value == "team"
        assert table.row_count == 1
        assert app.screen._selected_number == "3"
        await pilot.press("x")
        assert table.row_count == 0
        assert "No accounts match" in app.screen.query_one("#browser-empty", Static).render().plain
        await pilot.press("escape")
        assert table.row_count == 4
        assert table.has_focus


@pytest.mark.asyncio
async def test_context_actions_follow_the_selected_account(tmp_path):
    app = CswapApp(FakeSwitcher(roster(), tmp_path))
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        await pilot.press("m")
        menu = app.screen.query_one(ListView)
        ids = [item.action_id for item in menu.query(MenuItem)]
        assert "select:1" in ids and "remove:1" in ids
        await pilot.press("escape", "down", "down", "m")
        ids = [item.action_id for item in menu.query(MenuItem)]
        assert "select:3" in ids and "remove:3" in ids


@pytest.mark.asyncio
async def test_selection_survives_sync_reordering_and_removal(tmp_path):
    fake = FakeSwitcher(roster(), tmp_path)
    app = CswapApp(fake)
    async with app.run_test(size=(100, 32)) as pilot:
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
async def test_delete_requires_confirmation_and_removes_selected_account(tmp_path):
    fake = FakeSwitcher(roster(), tmp_path)
    app = CswapApp(fake)
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        await pilot.press("down", "delete")
        assert isinstance(app.screen, ConfirmModal)
        body = app.screen.query_one(".modal-body", Static).render().plain
        assert "Remove account 2" in body
        await pilot.press("n")
        assert not any(call[0] == "remove" for call in fake.calls)
        await pilot.press("delete", "y")
        await settle(pilot)
        assert ("remove", "2", True) in fake.calls
        assert app.screen.query_one(DataTable).row_count == 3


@pytest.mark.asyncio
async def test_delete_in_search_edits_text_without_removing_an_account(tmp_path):
    fake = FakeSwitcher(roster(), tmp_path)
    app = CswapApp(fake)
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        await pilot.press("/", "w", "o", "r", "k", "home", "delete")
        assert isinstance(app.screen, BrowserDashboardScreen)
        assert app.screen.query_one(Input).value == "ork"
        assert not any(call[0] == "remove" for call in fake.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(80, 24), (60, 20)])
async def test_compact_terminal_remains_usable(tmp_path, size):
    app = CswapApp(FakeSwitcher(roster(), tmp_path))
    async with app.run_test(size=size) as pilot:
        await settle(pilot)
        assert app.screen.query_one(DataTable).region.height >= 3
        await pilot.press("m")
        assert app.screen.query_one(ListView).has_focus
        await pilot.press("escape", "down", "s")
        await settle(pilot)
        assert ("switch_to", "2") in app.switcher.calls


def test_old_pool_keys_are_ignored_and_dropped_on_the_next_write(
    temp_home, mock_claude_config, monkeypatch
):
    import json

    from claude_swap.switcher import ClaudeAccountSwitcher
    switcher = ClaudeAccountSwitcher()
    monkeypatch.setattr(switcher, "_read_capture_credentials", lambda: '{"claudeAiOauth":{"accessToken":"test-token"}}')
    switcher.add_account()
    data = json.loads(switcher.sequence_file.read_text())
    data["accounts"]["1"].update(
        poolAccountId="account-id", poolOwned=False, poolShared=True, poolShareSwapLimit=80
    )
    switcher.sequence_file.write_text(json.dumps(data))
    account = switcher.accounts_snapshot(fetch=set()).accounts[0]
    assert account.number == "1" and account.switchable
    switcher.set_alias("1", "borrowed")
    record = json.loads(switcher.sequence_file.read_text())["accounts"]["1"]
    assert record["alias"] == "borrowed"
    assert not any(key.startswith("pool") for key in record)


def test_old_rule_keys_are_ignored_and_dropped_on_the_next_write(
    temp_home, mock_claude_config, monkeypatch
):
    import json

    from claude_swap.switcher import ClaudeAccountSwitcher
    switcher = ClaudeAccountSwitcher()
    monkeypatch.setattr(switcher, "_read_capture_credentials", lambda: '{"claudeAiOauth":{"accessToken":"test-token"}}')
    switcher.add_account()
    data = json.loads(switcher.sequence_file.read_text())
    rule_keys = {"swapLimit", "hardLimit", "hardLimitPace", "hardLimitTaper", "priority"}
    data["accounts"]["1"].update(
        swapLimit=80.0, hardLimit=50.0, hardLimitPace=True, hardLimitTaper=True, priority=2
    )
    switcher.sequence_file.write_text(json.dumps(data))
    assert not rule_keys & set(switcher._get_sequence_data()["accounts"]["1"])
    switcher.set_alias("1", "work")
    record = json.loads(switcher.sequence_file.read_text())["accounts"]["1"]
    assert record["alias"] == "work"
    assert not rule_keys & set(record)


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
    from claude_swap.tui.browser import account_state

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
