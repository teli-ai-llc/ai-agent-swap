"""Account records written by older versions: keys this version no longer
uses (the team pool, per-account rules) are ignored, and gone after the
next write."""

from __future__ import annotations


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
