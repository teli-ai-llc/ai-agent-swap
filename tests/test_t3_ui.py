import json
from types import SimpleNamespace

import pytest
from textual.widgets import Checkbox, Input

from claude_swap.settings import load_t3_settings, set_setting
from claude_swap.tui.app import CswapApp
from claude_swap.tui.autoview import AutoScreen
from claude_swap.tui.dialogs import ChoiceModal
from claude_swap.tui.modals import OutputModal, T3SyncModal
from tests.test_tui import FakeSwitcher, make_account, settle


@pytest.mark.asyncio
async def test_t3_key_saves_preferences_and_syncs(tmp_path, monkeypatch):
    fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
    calls = []
    def sync(switcher, **kwargs):
        settings = load_t3_settings(switcher.backup_dir)
        calls.append((settings.auto_sync, settings.settings_path))
        return {"added": ["provider"], "updated": [], "removed": [], "managedCount": 1, "errors": []}
    monkeypatch.setattr("claude_swap.t3_sync.sync_once", sync)
    app = CswapApp(fake)
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        await pilot.press("t")  # T3, for the highlighted account or for all
        assert isinstance(app.screen, ChoiceModal)
        await pilot.press("down", "enter")  # automatic sync of every account
        await pilot.pause()
        assert isinstance(app.screen, T3SyncModal)
        assert app.screen.query_one("#t3-enabled", Checkbox).value is False
        await pilot.click("#t3-enabled")
        app.screen.query_one("#t3-path", Input).value = str(tmp_path / "t3-settings.json")
        await pilot.click("#t3-save")
        await settle(pilot)
        assert (True, str(tmp_path / "t3-settings.json")) in calls
        assert isinstance(app.screen, OutputModal)


@pytest.mark.asyncio
async def test_auto_switch_screen_exposes_t3_toggle(tmp_path, monkeypatch):
    monkeypatch.setattr(AutoScreen, "_start_engine", lambda *args, **kwargs: None)
    app = CswapApp(FakeSwitcher([make_account(1, active=True)], tmp_path))
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        await pilot.press("g")
        assert isinstance(app.screen, AutoScreen)
        await pilot.press("i")
        assert isinstance(app.screen, T3SyncModal)
        await pilot.press("escape")
        assert isinstance(app.screen, AutoScreen)
        assert not load_t3_settings(tmp_path).auto_sync


@pytest.mark.asyncio
async def test_disabling_keeps_t3_provider_entries(tmp_path):
    target = tmp_path / "t3-settings.json"
    original = '{"providerInstances":{"cswap_test":{"driver":"claudeAgent"}}}'
    target.write_text(original)
    set_setting(tmp_path, "t3.autoSync", "true")
    set_setting(tmp_path, "t3.settingsPath", str(target))
    app = CswapApp(FakeSwitcher([make_account(1, active=True)], tmp_path))
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        app.action_t3_settings()
        await pilot.pause()
        await pilot.click("#t3-enabled")
        await pilot.click("#t3-save")
        await settle(pilot)
        assert load_t3_settings(tmp_path).auto_sync is False
        assert target.read_text() == original


def test_cli_enable_and_status_json(tmp_path, monkeypatch, capsys):
    from claude_swap.t3 import command
    fake = SimpleNamespace(backup_dir=tmp_path)
    monkeypatch.setattr("claude_swap.switcher.ClaudeAccountSwitcher", lambda: fake)
    def sync(switcher, **kwargs):
        assert load_t3_settings(switcher.backup_dir).auto_sync is True
        return {"added": ["provider"], "updated": [], "removed": [], "managedCount": 1, "errors": []}
    monkeypatch.setattr("claude_swap.t3_sync.sync_once", sync)
    command(["enable", "--settings-path", str(tmp_path / "t3-settings.json"), "--json"])
    assert json.loads(capsys.readouterr().out)["added"] == ["provider"]
    command(["status", "--json"])
    assert json.loads(capsys.readouterr().out)["enabled"] is True
    command(["disable", "--json"])
    assert json.loads(capsys.readouterr().out)["enabled"] is False


@pytest.mark.asyncio
async def test_t3_key_sets_the_highlighted_account_up_as_a_provider(tmp_path, monkeypatch):
    prepared = []
    monkeypatch.setattr(
        "claude_swap.t3.prepare_provider", lambda switcher, number: prepared.append(number) or {}
    )
    monkeypatch.setattr("claude_swap.t3.provider_setup_text", lambda provider: "Provider ready")
    app = CswapApp(FakeSwitcher([make_account(1, active=True), make_account(2)], tmp_path))
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        await pilot.press("down", "t")
        assert isinstance(app.screen, ChoiceModal)
        await pilot.press("enter")  # the first choice: this account
        await settle(pilot)
        assert prepared == ["2"]
        assert isinstance(app.screen, OutputModal)
