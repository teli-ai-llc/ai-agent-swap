"""Tests for environments: other machines reached over ssh (envs.py)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from claude_swap import envs
from claude_swap.envs import (
    CopyPlan,
    EnvError,
    Environment,
    RemoteResult,
    account_matches,
    add_environment,
    default_name,
    load_environments,
    merge_envelopes,
    plan_copy,
    remove_environment,
    resolve_environment,
    run_copy,
    select_accounts,
    snapshot_from_list_json,
    ssh_argv,
    usage_from_json,
)
from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.usage_store import UsageEntry

TELI = Environment("teli", "teli")


def _acc(number: str, email: str, alias: str = "", active: bool = False) -> AccountSnapshot:
    return AccountSnapshot(
        number=number,
        email=email,
        org_name="",
        org_uuid="",
        is_active=active,
        kind="oauth",
        switchable=True,
        usage=UsageEntry(),
        alias=alias,
    )


ACCOUNTS = (
    _acc("1", "jawadsahlan@gmail.com"),
    _acc("3", "jawad.a@origna8.com", alias="work"),
    _acc("9", "mahdi.rizk@teli.ai"),
    _acc("17", "Mahaude@teli.ai"),
)


def _snapshot(accounts=ACCOUNTS) -> AccountsSnapshot:
    return AccountsSnapshot(active_number=None, accounts=tuple(accounts), taken_at=0.0)


# ---------------------------------------------------------------------------
# The configured machines
# ---------------------------------------------------------------------------


class TestEnvironmentStore:
    def test_missing_file_is_no_machines(self, tmp_path: Path):
        assert load_environments(tmp_path) == []

    def test_add_then_load_keeps_order(self, tmp_path: Path):
        add_environment(tmp_path, "teli")
        add_environment(tmp_path, "jawad@build.example.com", name="build")
        assert load_environments(tmp_path) == [
            Environment("teli", "teli"),
            Environment("build", "jawad@build.example.com"),
        ]

    def test_name_defaults_to_the_short_host(self):
        assert default_name("jawad@build.example.com") == "build"
        assert default_name("teli") == "teli"
        assert default_name("10.0.0.7") == "10.0.0.7"

    def test_duplicate_name_is_refused_whatever_the_case(self, tmp_path: Path):
        add_environment(tmp_path, "teli")
        with pytest.raises(EnvError, match="already exists"):
            add_environment(tmp_path, "other-host", name="TELI")

    @pytest.mark.parametrize("host", ["", "-oProxyCommand=evil", "two words", "tab\there"])
    def test_unusable_host_is_refused(self, tmp_path: Path, host: str):
        with pytest.raises(EnvError, match="ssh host"):
            add_environment(tmp_path, host)
        assert load_environments(tmp_path) == []

    @pytest.mark.parametrize("name", ["add", "remove", "LIST"])
    def test_command_words_cannot_name_a_machine(self, tmp_path: Path, name: str):
        with pytest.raises(EnvError, match="command word"):
            add_environment(tmp_path, "teli", name=name)

    def test_remove(self, tmp_path: Path):
        add_environment(tmp_path, "teli")
        add_environment(tmp_path, "build")
        assert remove_environment(tmp_path, "TELI") == Environment("teli", "teli")
        assert load_environments(tmp_path) == [Environment("build", "build")]

    def test_remove_unknown_is_an_error(self, tmp_path: Path):
        with pytest.raises(EnvError, match="no machine named"):
            remove_environment(tmp_path, "teli")

    def test_damaged_file_and_bad_rows_are_ignored(self, tmp_path: Path):
        path = envs.environments_path(tmp_path)
        path.write_text("{not json", encoding="utf-8")
        assert load_environments(tmp_path) == []
        path.write_text(
            json.dumps(
                {
                    "environments": [
                        {"name": "teli", "host": "teli"},
                        {"name": "teli", "host": "again"},
                        {"name": "bad name", "host": "x"},
                        {"name": "nohost"},
                        "junk",
                    ]
                }
            ),
            encoding="utf-8",
        )
        assert load_environments(tmp_path) == [Environment("teli", "teli")]

    def test_resolve_prefers_a_configured_name_then_falls_back_to_a_host(self, tmp_path: Path):
        add_environment(tmp_path, "jawad@build.example.com", name="build")
        assert resolve_environment(tmp_path, "BUILD").host == "jawad@build.example.com"
        assert resolve_environment(tmp_path, "somebox") == Environment("somebox", "somebox")
        with pytest.raises(EnvError):
            resolve_environment(tmp_path, "-oBad")


# ---------------------------------------------------------------------------
# Running cswap on another machine
# ---------------------------------------------------------------------------


class TestRemote:
    def test_ssh_argv_quotes_arguments_and_ends_ssh_options(self):
        argv = ssh_argv(TELI, ["export", "-", "--account", "it's me"], batch=True)
        assert argv[0] == "ssh"
        assert "BatchMode=yes" in argv
        assert argv[-3:-1] == ["--", "teli"]
        assert argv[-1].endswith("""cswap export - --account 'it'"'"'s me'""")
        assert argv[-1].startswith("export PATH=")

    def test_interactive_use_lets_ssh_prompt(self):
        assert "BatchMode=yes" not in ssh_argv(TELI, ["list"], batch=False)

    def test_run_remote_reports_a_missing_ssh(self, monkeypatch):
        def boom(*args, **kwargs):
            raise FileNotFoundError("ssh")

        monkeypatch.setattr(subprocess, "run", boom)
        with pytest.raises(EnvError, match="ssh is not installed"):
            envs.run_remote(TELI, ["list"])

    def test_run_remote_reports_a_timeout(self, monkeypatch):
        def slow(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="ssh", timeout=5)

        monkeypatch.setattr(subprocess, "run", slow)
        with pytest.raises(EnvError, match="did not answer"):
            envs.run_remote(TELI, ["list"], timeout=5)

    def test_run_remote_passes_input_and_returns_output(self, monkeypatch):
        seen = {}

        def fake(argv, **kwargs):
            seen["argv"], seen["input"] = argv, kwargs["input"]
            return subprocess.CompletedProcess(argv, 3, stdout="out\n", stderr="warn\nError: no\n")

        monkeypatch.setattr(subprocess, "run", fake)
        result = envs.run_remote(TELI, ["import", "-"], input_text="payload")
        assert seen["input"] == "payload"
        assert result == RemoteResult(3, "out\n", "warn\nError: no\n")
        assert result.message == "Error: no"

    def test_failure_message_falls_back_to_the_exit_status(self):
        assert RemoteResult(255, "", "").message == "exit status 255"


# ---------------------------------------------------------------------------
# A remote machine's accounts
# ---------------------------------------------------------------------------

LIST_JSON = {
    "schemaVersion": 1,
    "activeAccountNumber": 15,
    "accounts": [
        {
            "number": 15,
            "email": "harsha@example.com",
            "organizationName": "Acme",
            "organizationUuid": "org-1",
            "active": True,
            "usageStatus": "ok",
            "alias": "main",
            "usage": {
                "sevenDay": {"pct": 18.0, "resetsAt": "2026-12-14T15:59:59+00:00", "countdown": "6d"},
                "scoped": [
                    {"pct": 26.0, "resetsAt": "2026-12-14T15:59:59+00:00", "name": "Fable"}
                ],
            },
            "usageFetchedAt": "2026-12-07T20:00:00Z",
            "usageAgeSeconds": 60.0,
        },
        {
            "number": 14,
            "email": "sarthak@example.com",
            "organizationName": "",
            "organizationUuid": "",
            "active": False,
            "usageStatus": "relogin_required",
            "usage": None,
            "disabled": True,
            "lastGoodUsage": {"sevenDay": {"pct": 87.0}},
            "lastGoodFetchedAt": "2026-12-06T20:00:00Z",
        },
        {
            "number": 2,
            "email": "broken@example.com",
            "active": False,
            "usageStatus": "unavailable",
            "usage": None,
            "usageError": "http-429",
        },
    ],
}


class TestRemoteSnapshot:
    def test_rows_become_account_snapshots(self):
        now = 1796673660.0  # 2026-12-07T20:01:00Z
        snap = snapshot_from_list_json(LIST_JSON, now=now)
        assert snap.active_number == "15"
        assert [a.number for a in snap.accounts] == ["15", "14", "2"]

        active = snap.accounts[0]
        assert (active.email, active.alias, active.org_name, active.is_active) == (
            "harsha@example.com", "main", "Acme", True,
        )
        assert active.usage.sentinel is None
        assert active.usage.last_good == {
            "seven_day": {"pct": 18.0, "resets_at": "2026-12-14T15:59:59+00:00"},
            "scoped": [
                {"pct": 26.0, "resets_at": "2026-12-14T15:59:59+00:00", "name": "Fable"}
            ],
        }
        assert active.usage.age_s == pytest.approx(60.0)

    def test_a_dead_login_keeps_its_last_good_reading(self):
        acc = snapshot_from_list_json(LIST_JSON).accounts[1]
        assert acc.usage.sentinel == USAGE_RELOGIN_REQUIRED
        assert acc.usage.last_good == {"seven_day": {"pct": 87.0}}
        assert acc.disabled is True

    def test_an_unavailable_row_carries_its_error(self):
        acc = snapshot_from_list_json(LIST_JSON).accounts[2]
        assert acc.usage.sentinel is None
        assert acc.usage.last_good is None
        assert acc.usage.last_error == "http-429"

    @pytest.mark.parametrize("payload", [None, [], {}, {"accounts": "nope"}])
    def test_an_unreadable_payload_is_an_error(self, payload):
        with pytest.raises(EnvError, match="format"):
            snapshot_from_list_json(payload)

    def test_usage_without_any_window_is_none(self):
        assert usage_from_json({}) is None
        assert usage_from_json({"sevenDay": {"pct": "high"}}) is None

    def test_spend_round_trips(self):
        usage = usage_from_json(
            {"spend": {"used": 1.5, "limit": 20, "pct": 7.5, "currency": "USD", "resetsAt": "x"}}
        )
        assert usage == {
            "spend": {"used": 1.5, "limit": 20, "pct": 7.5, "currency": "USD", "resets_at": "x"}
        }

    def test_remote_snapshot_asks_for_the_json_list(self, monkeypatch):
        calls = []

        def fake(env, args, **kwargs):
            calls.append((env, list(args)))
            return RemoteResult(0, json.dumps(LIST_JSON), "")

        monkeypatch.setattr(envs, "run_remote", fake)
        assert len(envs.remote_snapshot(TELI).accounts) == 3
        assert calls == [(TELI, ["list", "--json"])]

    def test_remote_snapshot_reports_the_remote_error(self, monkeypatch):
        monkeypatch.setattr(
            envs, "run_remote", lambda *a, **k: RemoteResult(127, "", "bash: cswap: command not found\n")
        )
        with pytest.raises(EnvError, match="teli: bash: cswap: command not found"):
            envs.remote_snapshot(TELI)

    def test_remote_snapshot_rejects_non_json(self, monkeypatch):
        monkeypatch.setattr(envs, "run_remote", lambda *a, **k: RemoteResult(0, "Accounts:\n", ""))
        with pytest.raises(EnvError, match="not JSON"):
            envs.remote_snapshot(TELI)


# ---------------------------------------------------------------------------
# Choosing accounts
# ---------------------------------------------------------------------------


def _emails(accounts) -> list[str]:
    return [a.email for a in accounts]


class TestSelectAccounts:
    def test_no_pattern_is_every_account(self):
        assert select_accounts(ACCOUNTS, []) == list(ACCOUNTS)
        assert select_accounts(ACCOUNTS, ["  "]) == list(ACCOUNTS)

    def test_leading_wildcard_ignores_case(self):
        assert _emails(select_accounts(ACCOUNTS, ["m*"])) == [
            "mahdi.rizk@teli.ai", "Mahaude@teli.ai",
        ]

    def test_wildcard_in_the_middle_and_at_both_ends(self):
        assert _emails(select_accounts(ACCOUNTS, ["*@gmail*"])) == ["jawadsahlan@gmail.com"]
        assert _emails(select_accounts(ACCOUNTS, ["j*.com"])) == [
            "jawadsahlan@gmail.com", "jawad.a@origna8.com",
        ]

    def test_star_alone_is_everything(self):
        assert select_accounts(ACCOUNTS, ["*"]) == list(ACCOUNTS)

    def test_without_a_wildcard_only_an_exact_match_counts(self):
        with pytest.raises(EnvError, match=r"no account matches 'm' \(use a \*"):
            select_accounts(ACCOUNTS, ["m"])
        assert _emails(select_accounts(ACCOUNTS, ["MAHDI.RIZK@teli.ai"])) == ["mahdi.rizk@teli.ai"]
        assert _emails(select_accounts(ACCOUNTS, ["9"])) == ["mahdi.rizk@teli.ai"]
        assert _emails(select_accounts(ACCOUNTS, ["work"])) == ["jawad.a@origna8.com"]

    def test_a_number_never_matches_part_of_another_number(self):
        assert _emails(select_accounts(ACCOUNTS, ["1"])) == ["jawadsahlan@gmail.com"]

    def test_wildcards_match_the_alias_too(self):
        assert _emails(select_accounts(ACCOUNTS, ["wo*"])) == ["jawad.a@origna8.com"]

    def test_only_star_is_special(self):
        assert not account_matches(_acc("1", "ab@x.com"), "a?@x.co*")
        assert account_matches(_acc("1", "a[b]@x.com"), "a[b]*")

    def test_several_patterns_are_a_union_in_list_order(self):
        assert _emails(select_accounts(ACCOUNTS, ["9", "*@gmail*", "m*"])) == [
            "jawadsahlan@gmail.com", "mahdi.rizk@teli.ai", "Mahaude@teli.ai",
        ]

    def test_one_unmatched_pattern_fails_the_whole_selection(self):
        with pytest.raises(EnvError, match="no account matches 'zz\\*'$"):
            select_accounts(ACCOUNTS, ["m*", "zz*"])


# ---------------------------------------------------------------------------
# Copying logins
# ---------------------------------------------------------------------------


def _envelope(*emails: str, active: int | None = None) -> str:
    return json.dumps(
        {
            "version": 1,
            "encrypted": False,
            "activeAccountNumber": active,
            "accounts": [{"email": e, "credentials": {"t": e}} for e in emails],
        }
    )


class TestPlanCopy:
    def test_needs_exactly_one_remote_side(self):
        with pytest.raises(EnvError, match="between this machine and one other"):
            plan_copy(None, source=None, dest=None, source_snapshot=_snapshot())
        with pytest.raises(EnvError, match="between this machine and one other"):
            plan_copy(None, source=TELI, dest=TELI, source_snapshot=_snapshot())

    def test_selection_and_names(self):
        plan = plan_copy(
            None, source=None, dest=TELI, patterns=["m*"], source_snapshot=_snapshot()
        )
        assert (plan.source_name, plan.dest_name) == ("this machine", "teli")
        assert _emails(plan.accounts) == ["mahdi.rizk@teli.ai", "Mahaude@teli.ai"]
        assert plan.everything is False

    def test_all_accounts_is_marked_as_everything(self):
        plan = plan_copy(None, source=TELI, dest=None, source_snapshot=_snapshot())
        assert plan.everything is True
        assert (plan.source_name, plan.dest_name) == ("teli", "this machine")

    def test_an_empty_source_is_an_error(self):
        with pytest.raises(EnvError, match="no accounts on teli"):
            plan_copy(None, source=TELI, dest=None, source_snapshot=_snapshot(()))

    def test_a_remote_source_is_listed_over_ssh(self, monkeypatch):
        monkeypatch.setattr(envs, "remote_snapshot", lambda env, batch=True: _snapshot())
        plan = plan_copy(None, source=TELI, dest=None, patterns=["9"])
        assert _emails(plan.accounts) == ["mahdi.rizk@teli.ai"]


class TestMergeEnvelopes:
    def test_accounts_are_concatenated_and_the_first_active_wins(self):
        merged = json.loads(
            merge_envelopes([_envelope("a@x"), _envelope("b@x", active=4), _envelope("c@x", active=9)])
        )
        assert [a["email"] for a in merged["accounts"]] == ["a@x", "b@x", "c@x"]
        assert merged["activeAccountNumber"] == 4

    @pytest.mark.parametrize("text", ["not json", "[]", '{"accounts": 3}'])
    def test_a_bad_envelope_is_an_error(self, text: str):
        with pytest.raises(EnvError):
            merge_envelopes([_envelope("a@x"), text])

    def test_nothing_to_merge_is_an_error(self):
        with pytest.raises(EnvError, match="nothing was exported"):
            merge_envelopes([])


class TestRunCopy:
    def _plan(self, *, source, dest, patterns=()):
        return plan_copy(
            None, source=source, dest=dest, patterns=patterns, source_snapshot=_snapshot()
        )

    def test_send_exports_each_chosen_slot_and_imports_once_on_the_remote(self, monkeypatch):
        exported: list[str | None] = []

        def export_text(switcher, account=None):
            exported.append(account)
            return _envelope(f"slot-{account}")

        calls = []

        def fake_remote(env, args, *, input_text=None, batch=True, timeout=0):
            calls.append((env, list(args), input_text, batch))
            return RemoteResult(0, "", "Done: 2 imported, 0 overwritten, 0 skipped\n")

        monkeypatch.setattr("claude_swap.transfer.export_text", export_text, raising=False)
        monkeypatch.setattr(envs, "run_remote", fake_remote)
        lines: list[str] = []
        run_copy(None, self._plan(source=None, dest=TELI, patterns=["m*"]), emit=lines.append)

        assert exported == ["9", "17"]
        (env, args, payload, batch), = calls
        assert (env, args, batch) == (TELI, ["import", "-"], True)
        assert [a["email"] for a in json.loads(payload)["accounts"]] == ["slot-9", "slot-17"]
        assert lines == ["Done: 2 imported, 0 overwritten, 0 skipped"]

    def test_send_everything_is_a_single_export(self, monkeypatch):
        exported: list[str | None] = []

        def export_text(switcher, account=None):
            exported.append(account)
            return _envelope("a@x", "b@x")

        monkeypatch.setattr("claude_swap.transfer.export_text", export_text, raising=False)
        monkeypatch.setattr(
            envs, "run_remote", lambda env, args, **k: RemoteResult(0, "", "")
        )
        run_copy(None, self._plan(source=None, dest=TELI), emit=lambda line: None)
        assert exported == [None]

    def test_force_reaches_the_remote_import(self, monkeypatch):
        seen = []
        monkeypatch.setattr(
            "claude_swap.transfer.export_text", lambda s, account=None: _envelope("a@x"), raising=False
        )
        monkeypatch.setattr(
            envs, "run_remote",
            lambda env, args, **k: seen.append(list(args)) or RemoteResult(0, "", ""),
        )
        run_copy(None, self._plan(source=None, dest=TELI), force=True, emit=lambda line: None)
        assert seen == [["import", "-", "--force"]]

    def test_a_failed_remote_import_still_shows_its_report_then_raises(self, monkeypatch):
        monkeypatch.setattr(
            "claude_swap.transfer.export_text", lambda s, account=None: _envelope("a@x"), raising=False
        )
        monkeypatch.setattr(
            envs, "run_remote",
            lambda env, args, **k: RemoteResult(1, "", "Error: unsupported export version\n"),
        )
        lines: list[str] = []
        with pytest.raises(EnvError, match="import logins on teli: Error: unsupported"):
            run_copy(None, self._plan(source=None, dest=TELI), emit=lines.append)
        assert lines == ["Error: unsupported export version"]

    def test_fetch_exports_remotely_by_slot_and_imports_locally(self, monkeypatch):
        remote_calls = []

        def fake_remote(env, args, *, input_text=None, batch=True, timeout=0):
            remote_calls.append(list(args))
            return RemoteResult(0, _envelope(f"slot-{args[-1]}"), "")

        imported = []

        def import_text(switcher, text, force=False):
            imported.append((json.loads(text), force))

        monkeypatch.setattr(envs, "run_remote", fake_remote)
        monkeypatch.setattr("claude_swap.transfer.import_text", import_text, raising=False)
        run_copy(None, self._plan(source=TELI, dest=None, patterns=["9", "work"]), force=True)

        assert remote_calls == [
            ["export", "-", "--account", "3"],
            ["export", "-", "--account", "9"],
        ]
        (envelope, force), = imported
        assert [a["email"] for a in envelope["accounts"]] == ["slot-3", "slot-9"]
        assert force is True

    def test_a_failed_remote_export_copies_nothing(self, monkeypatch):
        monkeypatch.setattr(
            envs, "run_remote",
            lambda env, args, **k: RemoteResult(1, "", "Error: account not found: 9\n"),
        )
        imported = []
        monkeypatch.setattr(
            "claude_swap.transfer.import_text",
            lambda *a, **k: imported.append(a),
            raising=False,
        )
        with pytest.raises(EnvError, match="export logins on teli: Error: account not found"):
            run_copy(None, self._plan(source=TELI, dest=None, patterns=["9"]))
        assert imported == []


def test_copy_plan_is_plain_data():
    plan = CopyPlan(source=None, dest=TELI, accounts=ACCOUNTS, everything=True)
    assert plan.source_name == "this machine"


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


@pytest.fixture
def backup_root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "backup"
    root.mkdir()
    monkeypatch.setattr("claude_swap.paths.get_backup_root", lambda: root)
    return root


class TestEnvCommand:
    def test_empty_list_says_how_to_add(self, backup_root, capsys):
        envs.env_command([])
        assert "cswap env add" in capsys.readouterr().out

    def test_add_then_list(self, backup_root, monkeypatch, capsys):
        monkeypatch.setattr(envs, "check_environment", lambda env, **kw: "cswap 0.28.0")
        envs.env_command(["add", "me@10.0.0.7", "--name", "studio"])
        assert "reachable: cswap 0.28.0" in capsys.readouterr().out
        assert load_environments(backup_root) == [Environment("studio", "me@10.0.0.7")]
        envs.env_command([])
        out = capsys.readouterr().out
        assert "studio" in out and "me@10.0.0.7" in out

    def test_add_keeps_the_machine_when_it_is_unreachable(self, backup_root, monkeypatch, capsys):
        def down(env, **kw):
            raise EnvError("teli: connection refused")

        monkeypatch.setattr(envs, "check_environment", down)
        envs.env_command(["add", "teli"])
        assert "not reachable yet" in capsys.readouterr().out
        assert load_environments(backup_root) == [TELI]

    def test_list_json(self, backup_root, capsys):
        add_environment(backup_root, "teli")
        envs.env_command(["--json"])
        assert json.loads(capsys.readouterr().out) == {
            "environments": [{"name": "teli", "host": "teli"}]
        }

    def test_remove(self, backup_root, capsys):
        add_environment(backup_root, "teli")
        envs.env_command(["remove", "teli"])
        assert load_environments(backup_root) == []
        assert "Removed teli" in capsys.readouterr().out

    def test_remove_unknown_exits_1(self, backup_root, capsys):
        with pytest.raises(SystemExit) as exc:
            envs.env_command(["remove", "nope"])
        assert exc.value.code == 1

    def test_check_exits_1_when_a_machine_is_down(self, backup_root, monkeypatch, capsys):
        add_environment(backup_root, "teli")
        add_environment(backup_root, "studio")

        def check(env, **kw):
            if env.name == "studio":
                raise EnvError("studio: timed out")
            return "cswap 0.28.0"

        monkeypatch.setattr(envs, "check_environment", check)
        with pytest.raises(SystemExit) as exc:
            envs.env_command(["check"])
        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "cswap 0.28.0" in out and "timed out" in out

    def test_name_shows_that_machines_accounts(self, backup_root, monkeypatch, capsys):
        add_environment(backup_root, "teli")
        calls = []

        def fake(env, args, **kw):
            calls.append((env, list(args)))
            return RemoteResult(0, "  1  a@example.com\n", "")

        monkeypatch.setattr(envs, "run_remote", fake)
        envs.env_command(["teli"])
        assert calls == [(TELI, ["list"])]
        assert "a@example.com" in capsys.readouterr().out

    def test_too_many_words_is_a_usage_error(self, backup_root, capsys):
        with pytest.raises(SystemExit) as exc:
            envs.env_command(["add", "a", "b"])
        assert exc.value.code == 2


class _FakeSwitcher:
    def __init__(self, backup_dir: Path, **_):
        self.backup_dir = backup_dir

    def accounts_snapshot(self, fetch=None):
        return _snapshot()


class TestCopyCommand:
    @pytest.fixture
    def switcher(self, backup_root, monkeypatch):
        monkeypatch.setattr(
            "claude_swap.switcher.ClaudeAccountSwitcher",
            lambda **kw: _FakeSwitcher(backup_root),
        )
        add_environment(backup_root, "teli")
        return backup_root

    def test_dry_run_lists_and_copies_nothing(self, switcher, monkeypatch, capsys):
        monkeypatch.setattr(envs, "run_copy", lambda *a, **kw: pytest.fail("copied on a dry run"))
        envs.copy_command(["teli", "m*", "--dry-run"], outward=True, prog="cswap send")
        out = capsys.readouterr().out
        assert "2 accounts" in out and "this machine to teli" in out
        assert "mahdi.rizk@teli.ai" in out and "Mahaude@teli.ai" in out
        assert "jawadsahlan" not in out
        assert "nothing copied" in out

    def test_send_copies_outward_with_force(self, switcher, monkeypatch, capsys):
        seen = {}

        def fake_copy(sw, plan, *, force, batch, **kw):
            seen.update(plan=plan, force=force, batch=batch)

        monkeypatch.setattr(envs, "run_copy", fake_copy)
        envs.copy_command(["teli", "9", "--force"], outward=True, prog="cswap send")
        assert seen["force"] is True and seen["batch"] is False
        assert seen["plan"].source is None and seen["plan"].dest == TELI
        assert _emails(seen["plan"].accounts) == ["mahdi.rizk@teli.ai"]

    def test_fetch_reads_the_other_machine(self, switcher, monkeypatch, capsys):
        seen = {}
        monkeypatch.setattr(envs, "remote_snapshot", lambda env, **kw: _snapshot(ACCOUNTS[:2]))
        monkeypatch.setattr(envs, "run_copy", lambda sw, plan, **kw: seen.update(plan=plan))
        envs.copy_command(["teli"], outward=False, prog="cswap fetch")
        plan = seen["plan"]
        assert plan.source == TELI and plan.dest is None and plan.everything
        assert "from teli to this machine" in capsys.readouterr().out

    def test_no_match_exits_1(self, switcher, capsys):
        with pytest.raises(SystemExit) as exc:
            envs.copy_command(["teli", "m"], outward=True, prog="cswap send")
        assert exc.value.code == 1
        assert "m" in capsys.readouterr().err

    def test_an_unconfigured_name_is_used_as_an_ssh_host(self, switcher, monkeypatch, capsys):
        seen = {}
        monkeypatch.setattr(envs, "run_copy", lambda sw, plan, **kw: seen.update(plan=plan))
        envs.copy_command(["me@box", "9"], outward=True, prog="cswap send")
        assert seen["plan"].dest.host == "me@box"


# ---------------------------------------------------------------------------
# End to end: real account stores on both sides, only ssh is replaced
# ---------------------------------------------------------------------------


class TestCopyBetweenRealStores:
    """Two real account stores in two home folders. ``run_remote`` is the
    only stand-in: it runs what the other machine's ``cswap`` would."""

    @pytest.fixture
    def machines(self, temp_home: Path, monkeypatch):
        import contextlib
        import io
        import os
        from unittest.mock import patch

        from claude_swap import transfer
        from tests.test_transfer import _linux_switcher, _seed_account

        here = _linux_switcher(temp_home)
        _seed_account(here, 1, "alice@example.com", alias="work")
        _seed_account(here, 2, "bob@example.com")
        _seed_account(here, 3, "mona@example.com")

        there_home = temp_home.parent / "there"
        there_home.mkdir()

        @contextlib.contextmanager
        def on_the_other_machine():
            with patch("pathlib.Path.home", return_value=there_home), patch.dict(
                os.environ, {"HOME": str(there_home)}
            ):
                yield

        with on_the_other_machine():
            there = _linux_switcher(there_home)
            _seed_account(there, 1, "zed@example.com")

        def fake_remote(env, args, *, input_text=None, **kw):
            out = io.StringIO()
            with on_the_other_machine(), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(out):
                if args[:2] == ["import", "-"]:
                    transfer.import_text(there, input_text, force="--force" in args)
                elif args[:2] == ["export", "-"]:
                    account = args[args.index("--account") + 1] if "--account" in args else None
                    print(transfer.export_text(there, account=account))
                else:
                    raise AssertionError(f"unexpected remote command: {args}")
            return RemoteResult(0, out.getvalue(), "")

        monkeypatch.setattr(envs, "run_remote", fake_remote)
        return here, there, on_the_other_machine

    @staticmethod
    def _emails(switcher) -> set[str]:
        return {acc["email"] for acc in switcher._get_sequence_data()["accounts"].values()}

    def test_send_a_wildcard_selection(self, machines):
        here, there, on_the_other_machine = machines
        report: list[str] = []
        plan = plan_copy(here, source=None, dest=TELI, patterns=["*o*@example.com"])
        assert _emails(plan.accounts) == ["bob@example.com", "mona@example.com"]
        run_copy(here, plan, emit=report.append)
        with on_the_other_machine():
            assert self._emails(there) == {
                "zed@example.com", "bob@example.com", "mona@example.com",
            }
            slot = there._resolve_account_identifier("bob@example.com")
            creds = json.loads(there._read_account_credentials(slot, "bob@example.com"))
            assert creds["_marker"] == "bob@example.com"
        assert any("bob@example.com" in line for line in report)
        assert self._emails(here) == {
            "alice@example.com", "bob@example.com", "mona@example.com",
        }

    def test_fetch_brings_the_other_machines_account_here(self, machines):
        here, there, on_the_other_machine = machines
        snapshot = _snapshot((_acc("1", "zed@example.com"),))
        plan = plan_copy(here, source=TELI, dest=None, source_snapshot=snapshot)
        assert plan.everything
        run_copy(here, plan, emit=lambda line: None)
        assert "zed@example.com" in self._emails(here)
        slot = here._resolve_account_identifier("zed@example.com")
        creds = json.loads(here._read_account_credentials(slot, "zed@example.com"))
        assert creds["_marker"] == "zed@example.com"
