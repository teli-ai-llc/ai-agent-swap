"""Environments: other machines running cswap, reached over ssh.

An environment is a name plus an ssh destination. With one configured, this
machine can look at the accounts stored there and copy logins either way::

    cswap env add teli
    cswap env teli                 # the accounts on teli
    cswap send teli 'm*'           # this machine -> teli
    cswap fetch teli '*@gmail*'    # teli -> this machine

A copy runs ``export`` on the source and ``import`` on the destination with
the export envelope held in memory in between: no login is written to a file
on either machine, and the remote side needs nothing newer than a cswap that
has ``export -`` / ``import -`` / ``list --json``.

Everything that talks to a remote machine goes through :func:`run_remote`,
so the TUI and the tests have one seam to replace.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Sequence

from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.json_output import (
    USAGE_API_KEY,
    USAGE_FOREIGN_CREDENTIAL,
    USAGE_KEYCHAIN_UNAVAILABLE,
    USAGE_NO_CREDENTIALS,
    USAGE_RELOGIN_REQUIRED,
    USAGE_TOKEN_EXPIRED,
)
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.usage_store import UsageEntry

if TYPE_CHECKING:
    from claude_swap.switcher import ClaudeAccountSwitcher

ENVIRONMENTS_FILE = "environments.json"
FILE_VERSION = 1

#: The name every surface uses for the machine cswap is running on.
LOCAL_NAME = "this machine"

#: Words ``cswap env`` reads as an action, so they cannot name a machine.
RESERVED_NAMES = frozenset({"add", "remove", "rm", "list", "ls", "check", "help"})

CONNECT_TIMEOUT_S = 10
#: Whole-command ceiling for a remote cswap call. A listing can wait on the
#: remote's own usage fetches, so this is well above the connect timeout.
REMOTE_TIMEOUT_S = 90

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

# A non-interactive ssh shell often lacks ~/.local/bin, where `uv tool` and
# pipx install cswap. Prepending it costs nothing where it is already there.
_REMOTE_PREFIX = 'export PATH="$HOME/.local/bin:$PATH"; '

_SENTINEL_BY_STATUS = {
    "token_expired": USAGE_TOKEN_EXPIRED,
    "api_key": USAGE_API_KEY,
    "keychain_unavailable": USAGE_KEYCHAIN_UNAVAILABLE,
    "relogin_required": USAGE_RELOGIN_REQUIRED,
    "foreign_credential": USAGE_FOREIGN_CREDENTIAL,
    "no_credentials": USAGE_NO_CREDENTIALS,
}


class EnvError(ClaudeSwitchError):
    """A machine is unknown, unreachable, or answered with something unusable."""


@dataclass(frozen=True)
class Environment:
    """One other machine: ``name`` is what the user calls it, ``host`` is
    what ssh is given (a config alias or ``user@host``)."""

    name: str
    host: str


@dataclass(frozen=True)
class RemoteResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def message(self) -> str:
        """The most useful single line of a failure: the last non-empty line
        of stderr, else of stdout."""
        for stream in (self.stderr, self.stdout):
            lines = [line.strip() for line in stream.splitlines() if line.strip()]
            if lines:
                return lines[-1]
        return f"exit status {self.returncode}"


# ---------------------------------------------------------------------------
# The configured machines
# ---------------------------------------------------------------------------


def environments_path(backup_root: Path) -> Path:
    return backup_root / ENVIRONMENTS_FILE


def load_environments(backup_root: Path) -> list[Environment]:
    """The configured machines, in the order they were added. A missing or
    unreadable file is an empty list: nothing here is worth failing a command
    over, and the next ``env add`` rewrites the file."""
    try:
        raw = json.loads(environments_path(backup_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = raw.get("environments") if isinstance(raw, dict) else None
    out: list[Environment] = []
    seen: set[str] = set()
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        name, host = row.get("name"), row.get("host")
        if (
            isinstance(name, str)
            and isinstance(host, str)
            and host.strip()
            and _NAME_RE.match(name)
            and name.lower() not in seen
        ):
            seen.add(name.lower())
            out.append(Environment(name, host.strip()))
    return out


def save_environments(backup_root: Path, environments: Sequence[Environment]) -> None:
    from claude_swap.settings import atomic_write_json

    atomic_write_json(
        environments_path(backup_root),
        {
            "version": FILE_VERSION,
            "environments": [{"name": e.name, "host": e.host} for e in environments],
        },
    )


def validate_name(name: str) -> str:
    name = name.strip()
    if not _NAME_RE.match(name):
        raise EnvError(
            f"'{name}' is not a usable name: use letters, digits, '-', '_' and '.', "
            "starting with a letter or digit"
        )
    if name.lower() in RESERVED_NAMES:
        raise EnvError(f"'{name}' is a command word and cannot name a machine")
    return name


def validate_host(host: str) -> str:
    """An ssh destination. Refuses anything ssh would read as an option or
    that a shell could split, since the value is handed to ssh as-is."""
    host = host.strip()
    if not host or host.startswith("-") or any(c.isspace() for c in host):
        raise EnvError(f"'{host}' is not a usable ssh host")
    return host


def default_name(host: str) -> str:
    """``user@box.example.com`` -> ``box``: what most people would call it."""
    base = host.rsplit("@", 1)[-1].split(":", 1)[0]
    if not re.match(r"^\d+(\.\d+){3}$", base):  # keep a bare IPv4 address whole
        base = base.split(".", 1)[0]
    return base


def add_environment(backup_root: Path, host: str, name: str | None = None) -> Environment:
    host = validate_host(host)
    env = Environment(validate_name(name or default_name(host)), host)
    current = load_environments(backup_root)
    if any(e.name.lower() == env.name.lower() for e in current):
        raise EnvError(f"a machine named '{env.name}' already exists")
    save_environments(backup_root, [*current, env])
    return env


def remove_environment(backup_root: Path, name: str) -> Environment:
    current = load_environments(backup_root)
    match = next((e for e in current if e.name.lower() == name.strip().lower()), None)
    if match is None:
        raise EnvError(f"no machine named '{name}'")
    save_environments(backup_root, [e for e in current if e is not match])
    return match


def resolve_environment(backup_root: Path, name_or_host: str) -> Environment:
    """A configured machine by name; otherwise the argument is taken as an
    ssh host, so a one-off ``cswap send somebox`` needs no ``env add``."""
    wanted = name_or_host.strip()
    for env in load_environments(backup_root):
        if env.name.lower() == wanted.lower():
            return env
    host = validate_host(wanted)
    return Environment(host, host)


# ---------------------------------------------------------------------------
# Running cswap on another machine
# ---------------------------------------------------------------------------


def ssh_argv(env: Environment, args: Sequence[str], *, batch: bool) -> list[str]:
    """The local command line that runs ``cswap <args>`` on ``env``.

    ``batch`` forbids ssh from prompting (password, passphrase, unknown host
    key): required wherever nobody is at a prompt to answer, such as the TUI,
    where a prompt would also corrupt the screen.
    """
    command = _REMOTE_PREFIX + "cswap " + " ".join(shlex.quote(a) for a in args)
    argv = ["ssh", "-o", f"ConnectTimeout={CONNECT_TIMEOUT_S}"]
    if batch:
        argv += ["-o", "BatchMode=yes"]
    # `--` ends ssh's own options, so a host can never be read as one.
    return [*argv, "--", env.host, command]


def run_remote(
    env: Environment,
    args: Sequence[str],
    *,
    input_text: str | None = None,
    batch: bool = True,
    timeout: float = REMOTE_TIMEOUT_S,
) -> RemoteResult:
    """Run ``cswap <args>`` on ``env`` and return what it said.

    Never raises for a remote failure: the caller decides what a non-zero
    exit means. Raises :class:`EnvError` only when ssh itself cannot
    be run or the call times out.
    """
    try:
        proc = subprocess.run(
            ssh_argv(env, args, batch=batch),
            input=input_text if input_text is not None else "",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise EnvError("ssh is not installed on this machine") from exc
    except subprocess.TimeoutExpired as exc:
        raise EnvError(f"{env.name} did not answer within {int(timeout)}s") from exc
    return RemoteResult(proc.returncode, proc.stdout, proc.stderr)


def _require_ok(env: Environment, result: RemoteResult, doing: str) -> RemoteResult:
    if result.returncode != 0:
        raise EnvError(f"could not {doing} on {env.name}: {result.message}")
    return result


def check_environment(env: Environment, *, batch: bool = True) -> str:
    """The cswap version on ``env`` (``"cswap 0.27.0"``); raises when the
    machine is unreachable or has no cswap."""
    result = _require_ok(env, run_remote(env, ["--version"], batch=batch, timeout=30), "reach cswap")
    return result.stdout.strip() or "cswap"


# ---------------------------------------------------------------------------
# A remote machine's accounts, in the shape the UI already draws
# ---------------------------------------------------------------------------


def _epoch(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _window_from_json(window: object) -> dict | None:
    """One usage window, back from ``json_output._window_to_json``."""
    if not isinstance(window, dict) or not isinstance(window.get("pct"), (int, float)):
        return None
    out: dict = {"pct": window["pct"]}
    if window.get("resetsAt"):
        out["resets_at"] = window["resetsAt"]
    if isinstance(window.get("name"), str):
        out["name"] = window["name"]
    return out


def usage_from_json(usage: object) -> dict | None:
    """The inverse of ``json_output.usage_to_json``: a ``list --json`` usage
    block as the internal usage dict the renderers read."""
    if not isinstance(usage, dict):
        return None
    out: dict = {}
    for json_key, key in (("fiveHour", "five_hour"), ("sevenDay", "seven_day")):
        window = _window_from_json(usage.get(json_key))
        if window is not None:
            out[key] = window
    scoped = [w for w in map(_window_from_json, usage.get("scoped") or []) if w and "name" in w]
    if scoped:
        out["scoped"] = scoped
    spend = usage.get("spend")
    if isinstance(spend, dict) and all(k in spend for k in ("used", "limit", "pct", "currency")):
        spend_out = {k: spend[k] for k in ("used", "limit", "pct", "currency")}
        if spend.get("resetsAt"):
            spend_out["resets_at"] = spend["resetsAt"]
        out["spend"] = spend_out
    return out or None


def _account_from_row(row: dict, now: float) -> AccountSnapshot:
    status = str(row.get("usageStatus") or "unavailable")
    usage = usage_from_json(row.get("usage"))
    fetched_at = _epoch(row.get("usageFetchedAt"))
    if usage is None:
        # Nothing current: fall back to the last good reading the remote kept.
        usage = usage_from_json(row.get("lastGoodUsage"))
        fetched_at = _epoch(row.get("lastGoodFetchedAt"))
    return AccountSnapshot(
        number=str(row.get("number", "")),
        email=str(row.get("email") or ""),
        org_name=str(row.get("organizationName") or ""),
        org_uuid=str(row.get("organizationUuid") or ""),
        is_active=bool(row.get("active")),
        kind="api_key" if status == "api_key" else "oauth",
        switchable=status != "no_credentials",
        usage=UsageEntry(
            sentinel=_SENTINEL_BY_STATUS.get(status),
            last_good=usage,
            fetched_at=fetched_at,
            age_s=max(0.0, now - fetched_at) if fetched_at is not None else None,
            last_error=row.get("usageError") if isinstance(row.get("usageError"), str) else None,
        ),
        alias=str(row.get("alias") or ""),
        disabled=bool(row.get("disabled")),
    )


def snapshot_from_list_json(payload: object, now: float | None = None) -> AccountsSnapshot:
    """A ``cswap list --json`` payload as an :class:`AccountsSnapshot`, so a
    remote machine's accounts render through the same code as local ones."""
    if not isinstance(payload, dict) or not isinstance(payload.get("accounts"), list):
        raise EnvError("the account list was not in a format this cswap understands")
    now = time.time() if now is None else now
    accounts = tuple(
        _account_from_row(row, now) for row in payload["accounts"] if isinstance(row, dict)
    )
    active = payload.get("activeAccountNumber")
    return AccountsSnapshot(
        active_number=str(active) if active is not None else None,
        accounts=accounts,
        taken_at=now,
    )


def remote_snapshot(env: Environment, *, batch: bool = True) -> AccountsSnapshot:
    """The accounts on ``env`` right now."""
    result = _require_ok(env, run_remote(env, ["list", "--json"], batch=batch), "list accounts")
    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        raise EnvError(f"{env.name} sent an account list that is not JSON") from exc
    return snapshot_from_list_json(payload)


# ---------------------------------------------------------------------------
# Choosing accounts
# ---------------------------------------------------------------------------


def has_wildcard(pattern: str) -> bool:
    return "*" in pattern


def account_matches(acc: AccountSnapshot, pattern: str) -> bool:
    """Whether one account answers to ``pattern``.

    With a ``*`` the pattern is a wildcard over the email and the alias,
    ignoring case (``m*``, ``*@gmail*``, ``m*.com``); ``*`` is the only
    special character. Without one it must be the account exactly: its slot
    number, its alias or its full email.
    """
    pattern = pattern.strip()
    if not pattern:
        return False
    if not has_wildcard(pattern):
        return pattern == acc.number or pattern.lower() in (acc.email.lower(), acc.alias.lower())
    # Built by hand rather than with fnmatch, which would also give ? and
    # [...] a meaning: only * is part of this contract.
    regex = re.compile(
        ".*".join(re.escape(part) for part in pattern.split("*")), re.IGNORECASE | re.DOTALL
    )
    return any(regex.fullmatch(value) for value in (acc.email, acc.alias) if value)


def select_accounts(
    accounts: Iterable[AccountSnapshot], patterns: Sequence[str]
) -> list[AccountSnapshot]:
    """The accounts matching any of ``patterns``, in list order, each once.
    No patterns means every account. A pattern that matches nothing is an
    error, so a typo never silently copies less than was asked for."""
    accounts = list(accounts)
    wanted = [p for p in (p.strip() for p in patterns) if p]
    if not wanted:
        return accounts
    for pattern in wanted:
        if not any(account_matches(acc, pattern) for acc in accounts):
            hint = "" if has_wildcard(pattern) else " (use a * for a wildcard, like 'm*')"
            raise EnvError(f"no account matches '{pattern}'{hint}")
    return [acc for acc in accounts if any(account_matches(acc, p) for p in wanted)]


# ---------------------------------------------------------------------------
# Copying logins between machines
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CopyPlan:
    """What a copy will do, decided before any login is read."""

    source: Environment | None  # None is this machine
    dest: Environment | None
    accounts: tuple[AccountSnapshot, ...]
    everything: bool  # every account on the source, taken in one export

    @property
    def source_name(self) -> str:
        return self.source.name if self.source else LOCAL_NAME

    @property
    def dest_name(self) -> str:
        return self.dest.name if self.dest else LOCAL_NAME


def plan_copy(
    switcher: "ClaudeAccountSwitcher",
    *,
    source: Environment | None,
    dest: Environment | None,
    patterns: Sequence[str] = (),
    batch: bool = True,
    source_snapshot: AccountsSnapshot | None = None,
) -> CopyPlan:
    """Work out which accounts a copy covers. Exactly one side is remote."""
    if (source is None) == (dest is None):
        raise EnvError("a copy goes between this machine and one other machine")
    if source_snapshot is None:
        source_snapshot = (
            switcher.accounts_snapshot(fetch=set())
            if source is None
            else remote_snapshot(source, batch=batch)
        )
    if not source_snapshot.accounts:
        where = source.name if source else LOCAL_NAME
        raise EnvError(f"there are no accounts on {where}")
    chosen = select_accounts(source_snapshot.accounts, patterns)
    return CopyPlan(
        source=source,
        dest=dest,
        accounts=tuple(chosen),
        everything=len(chosen) == len(source_snapshot.accounts),
    )


def merge_envelopes(texts: Sequence[str]) -> str:
    """Several single-account export envelopes as one, so the destination
    imports them in a single validated pass."""
    merged: dict | None = None
    for text in texts:
        try:
            envelope = json.loads(text)
        except ValueError as exc:
            raise EnvError("an export came back as something other than JSON") from exc
        if not isinstance(envelope, dict) or not isinstance(envelope.get("accounts"), list):
            raise EnvError("an export came back without any accounts")
        if merged is None:
            merged = envelope
            continue
        merged["accounts"].extend(envelope["accounts"])
        if merged.get("activeAccountNumber") is None:
            merged["activeAccountNumber"] = envelope.get("activeAccountNumber")
    if merged is None:
        raise EnvError("nothing was exported")
    return json.dumps(merged)


def _export(switcher, plan: CopyPlan, batch: bool) -> str:
    from claude_swap import transfer

    def one(account: str | None) -> str:
        if plan.source is None:
            return transfer.export_text(switcher, account=account)
        args = ["export", "-"] + (["--account", account] if account else [])
        result = _require_ok(
            plan.source, run_remote(plan.source, args, batch=batch), "export logins"
        )
        return result.stdout

    if plan.everything:
        return one(None)
    # Slot numbers are the source's own, so they name each account exactly
    # even where two accounts share an email.
    return merge_envelopes([one(acc.number) for acc in plan.accounts])


def run_copy(
    switcher: "ClaudeAccountSwitcher",
    plan: CopyPlan,
    *,
    force: bool = False,
    batch: bool = True,
    emit: Callable[[str], None] = print,
) -> None:
    """Copy the planned logins. The destination's own import report (what was
    imported, overwritten or skipped) is passed to ``emit`` line by line."""
    from claude_swap import transfer

    payload = _export(switcher, plan, batch)
    if plan.dest is None:
        transfer.import_text(switcher, payload, force=force)
        return
    args = ["import", "-"] + (["--force"] if force else [])
    result = run_remote(plan.dest, args, input_text=payload, batch=batch)
    for line in (result.stderr + result.stdout).splitlines():
        if line.strip():
            emit(line.rstrip())
    _require_ok(plan.dest, result, "import logins")



# ---------------------------------------------------------------------------
# Command line: `cswap env`, `cswap send`, `cswap fetch`
# ---------------------------------------------------------------------------


def _account_line(acc: AccountSnapshot) -> str:
    label = f"{acc.alias} ({acc.email})" if acc.alias else acc.email
    return f"  {acc.number:>3}  {label}"


def env_command(argv: list[str], *, prog: str = "cswap env") -> None:
    """``cswap env [add HOST [--name NAME] | remove NAME | check [NAME] | NAME]``."""
    import argparse
    import sys

    from claude_swap import paths
    from claude_swap.printer import accent, dimmed, error

    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Other machines running cswap, reached over ssh. With one added, "
            "`cswap send` and `cswap fetch` copy logins to and from it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Examples:
  {prog}                         list the machines
  {prog} add teli                add an ssh host (the name defaults to the host)
  {prog} add me@10.0.0.7 --name studio
  {prog} teli                    show the accounts on teli
  {prog} check                   test every machine and show its cswap version
  {prog} remove teli
        """,
    )
    parser.add_argument("words", nargs="*", metavar="ARG", help="see the examples below")
    parser.add_argument("--name", help="With 'add': what to call the machine")
    parser.add_argument("--json", action="store_true", help="With no arguments: list as JSON")
    args = parser.parse_args(argv)
    backup_root = paths.get_backup_root()
    words = args.words
    action = words[0].lower() if words else "list"

    def expect(count: int, usage: str) -> None:
        if len(words) != count:
            parser.error(f"usage: {prog} {usage}")

    try:
        if action in ("list", "ls"):
            expect(len(words) and 1, "")
            machines = load_environments(backup_root)
            if args.json:
                print(json.dumps({"environments": [{"name": e.name, "host": e.host} for e in machines]}))
            elif not machines:
                print(f"No machines yet. Add one with: {prog} add <ssh-host>")
            else:
                width = max(len(e.name) for e in machines)
                for e in machines:
                    print(f"  {accent(e.name.ljust(width))}  {dimmed(e.host)}")
        elif action == "add":
            expect(2, "add <ssh-host> [--name NAME]")
            env = add_environment(backup_root, words[1], args.name)
            print(f"Added {accent(env.name)} ({env.host})")
            try:
                print(f"  reachable: {check_environment(env, batch=False)}")
            except EnvError as exc:
                print(f"  {dimmed(f'not reachable yet: {exc}')}")
        elif action in ("remove", "rm"):
            expect(2, "remove <name>")
            env = remove_environment(backup_root, words[1])
            print(f"Removed {env.name} ({env.host}). Nothing on that machine was changed.")
        elif action == "check":
            if len(words) > 2:
                parser.error(f"usage: {prog} check [name]")
            machines = (
                [resolve_environment(backup_root, words[1])]
                if len(words) == 2
                else load_environments(backup_root)
            )
            if not machines:
                print(f"No machines yet. Add one with: {prog} add <ssh-host>")
            failed = False
            for env in machines:
                try:
                    print(f"  {accent(env.name)}  {check_environment(env, batch=False)}")
                except EnvError as exc:
                    failed = True
                    print(f"  {accent(env.name)}  {exc}")
            if failed:
                sys.exit(1)
        else:
            expect(1, "<name>")
            env = resolve_environment(backup_root, words[0])
            result = _require_ok(env, run_remote(env, ["list"], batch=False), "list accounts")
            sys.stdout.write(result.stdout)
    except ClaudeSwitchError as exc:
        error(f"Error: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def copy_command(argv: list[str], *, outward: bool, prog: str) -> None:
    """``cswap send MACHINE [PATTERN ...]`` and ``cswap fetch MACHINE [PATTERN ...]``."""
    import argparse
    import sys

    from claude_swap.printer import accent, dimmed, error
    from claude_swap.switcher import ClaudeAccountSwitcher

    direction = "from this machine to MACHINE" if outward else "from MACHINE to this machine"
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            f"Copy account logins {direction}, over ssh. Nothing is written to "
            "a file on either machine."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Which accounts: with a *, a pattern is matched against emails and aliases,
ignoring case. Without one it must match exactly: a slot number, an alias or
a full email. No pattern means every account. Quote anything with a * so the
shell does not expand it.

Examples:
  {prog} teli                    every account
  {prog} teli 'm*'               accounts starting with m
  {prog} teli '*@gmail*' 9       gmail accounts, and slot 9
  {prog} teli 'm*' --force       replace them if they are already there
  {prog} teli --dry-run          show what would be copied
        """,
    )
    parser.add_argument("machine", metavar="MACHINE", help="A name from `cswap env`, or an ssh host")
    parser.add_argument("patterns", nargs="*", metavar="PATTERN", help="Which accounts (default: all)")
    parser.add_argument(
        "--force", action="store_true",
        help="Replace accounts that already exist on the receiving machine "
             "(without it they are skipped unless their saved login is dead)",
    )
    parser.add_argument("--dry-run", action="store_true", help="List what would be copied; copy nothing")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        env = resolve_environment(switcher.backup_dir, args.machine)
        plan = plan_copy(
            switcher,
            source=None if outward else env,
            dest=env if outward else None,
            patterns=args.patterns,
            batch=False,
        )
        count = len(plan.accounts)
        print(
            f"{accent('Copying')} {count} account{'' if count == 1 else 's'} "
            f"from {plan.source_name} to {plan.dest_name}:"
        )
        for acc in plan.accounts:
            print(_account_line(acc))
        if args.dry_run:
            print(dimmed("Dry run: nothing copied."))
            return
        run_copy(switcher, plan, force=args.force, batch=False)
    except ClaudeSwitchError as exc:
        error(f"Error: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


__all__ = [
    "CopyPlan",
    "Environment",
    "EnvError",
    "LOCAL_NAME",
    "RemoteResult",
    "account_matches",
    "add_environment",
    "check_environment",
    "copy_command",
    "default_name",
    "env_command",
    "load_environments",
    "merge_envelopes",
    "plan_copy",
    "remote_snapshot",
    "remove_environment",
    "resolve_environment",
    "run_copy",
    "run_remote",
    "save_environments",
    "select_accounts",
    "snapshot_from_list_json",
    "ssh_argv",
    "usage_from_json",
    "validate_host",
    "validate_name",
]
