import json
import sys
from unittest.mock import MagicMock

import pytest

from claude_swap import cli
from claude_swap.account_catalog import account_catalog


def payload():
    return {"schemaVersion": 1, "activeAccountNumber": 1, "accounts": [
        {"number": n, "email": f"user{n}@example.com", "alias": "work" if n == 2 else "",
         "active": n == 1, "usageStatus": "ok", "usage": {"fiveHour": {"pct": 20}}}
        for n in range(1, 5)
    ]}


def test_search_filters_without_mutating_payload():
    original = payload()
    filtered = account_catalog(original, search=" WORK ")
    assert [row["number"] for row in filtered["accounts"]] == [2]
    assert filtered["activeAccountNumber"] == 1
    assert len(original["accounts"]) == 4
    assert [row["number"] for row in account_catalog(original)["accounts"]] == [1, 2, 3, 4]


@pytest.mark.parametrize("json_mode", [True, False])
def test_cli_search_and_compact_listing(monkeypatch, capsys, json_mode):
    switcher = MagicMock()
    switcher.list_accounts.return_value = payload()
    switcher.best_pick.return_value = (None, {})
    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", lambda **kwargs: switcher)
    monkeypatch.setattr("claude_swap.update_check.check_for_update", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["cswap", "list", "--search", "user3", "--compact"] + (["--json"] if json_mode else []))
    cli.main()
    out = capsys.readouterr().out
    if json_mode:
        assert [row["number"] for row in json.loads(out)["accounts"]] == [3]
    else:
        assert "user3@example.com" in out
        assert "user1@example.com" not in out and "user2@example.com" not in out


def test_filters_rejected_for_switch(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["cswap", "switch", "--search", "work"])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2


def test_compact_listing_shows_countdowns_and_the_best_pick(monkeypatch, capsys):
    from datetime import datetime, timedelta, timezone

    from claude_swap import recommend

    reset = (datetime.now(timezone.utc) + timedelta(hours=30)).isoformat()
    data = payload()
    data["accounts"][2]["usage"] = {
        # An old reading's 5-hour window: that limit is gone, so not listed.
        "fiveHour": {"pct": 33, "countdown": "2h 13m"},
        "sevenDay": {"pct": 60, "resetsAt": reset, "countdown": "1d 6h"},
        "scoped": [{"name": "Fable", "pct": 20, "resetsAt": reset, "countdown": "1d 6h"}],
    }
    switcher = MagicMock()
    switcher.list_accounts.return_value = data
    outlook = recommend.Outlook(40.0, 40.0, None, 1.3, "7d", None)
    switcher.best_pick.return_value = ("3", {"3": outlook})
    switcher.account_email.return_value = "user3@example.com"
    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", lambda **kwargs: switcher)
    monkeypatch.setattr("claude_swap.update_check.check_for_update", lambda _: None)
    monkeypatch.setenv("COLUMNS", "120")
    monkeypatch.setattr(sys, "argv", ["cswap", "list", "--compact"])
    cli.main()
    out = capsys.readouterr().out
    assert "Fable used" in out and "7d used" in out and "5h" not in out
    assert "60% · 1d 6h" in out
    assert "20% · 1d 6h" in out
    assert "33%" not in out and "2h 13m" not in out
    assert out.index("Fable used") < out.index("7d used")
    assert "★ Best pick: user3@example.com — 40% left this week" in out
