"""Time-aware account ranking: auto-switch's choice and every "best pick".

Headroom alone treats "40% left, resets in 8 hours" and "40% left, resets in
6 days" as equal. They are not: the first account's quota is gone in 8 hours
whether you use it or not, the second's will still be there tomorrow. The
ranking is by **urgency** — the weekly room an account has left
divided by the hours until that weekly window resets, i.e. the burn rate (in
% per hour) you would need to use all of it before it expires. The account
whose quota is closest to being wasted wins; fresh weekly quota is saved.

A landing floor keeps that from picking something useless: the account's
*binding* headroom (the tightest window, 5-hour included) must be at least
:data:`MIN_LANDING_HEADROOM_PCT`, so an account that is about to hit its
5-hour limit is never the pick however urgent its week.

Pure functions over the same usage dicts the engine decides on, so the
engine, ``cswap list``, the TUI, and the menu bar all agree on the pick.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from claude_swap import oauth
from claude_swap.poll_policy import parse_reset_ts

FIVE_HOUR_S = 5 * 3600.0
WEEK_S = 7 * 86400.0

# Binding headroom an account needs to be worth landing on.
MIN_LANDING_HEADROOM_PCT = 10.0
# Below the switch threshold, `smart` moves only when the target's quota is
# clearly more perishable than the active one's: by this ratio AND by at
# least MIN_URGENCY_GAIN %/h. Burning the target lowers its urgency, so the
# ratio is also what stops a move from immediately undoing itself.
URGENCY_RATIO = 1.5
MIN_URGENCY_GAIN = 0.25
# Hours are floored so a reset minutes away cannot produce an unbounded
# score; a window with no known reset counts as a whole week away.
MIN_HOURS = 1.0


def project_resets(usage: dict | None, now: float) -> tuple[dict | None, bool]:
    """``usage`` with every window whose reset has passed rolled forward.

    A cached reading can outlive its own window: a 5-hour window that reset
    20 minutes ago still says 92% until the next fetch. The usage API resets
    a window to 0% at ``resets_at``, so a passed window is projected to 0%,
    marked ``rolled``. Weekly windows keep a fixed cadence, so their
    ``resets_at`` moves forward by whole weeks; a 5-hour window only starts
    again with the next message, so its next reset is unknown and dropped.
    Returns ``(projected, any_rolled)``; the input is never mutated.
    """
    if not isinstance(usage, dict):
        return usage, False
    rolled = False

    def roll(window: object, period_s: float | None) -> object:
        nonlocal rolled
        if not isinstance(window, dict):
            return window
        ts = parse_reset_ts(window.get("resets_at"))
        if ts is None or ts > now:
            return window
        rolled = True
        out = {
            k: v for k, v in window.items()
            if k not in ("countdown", "clock", "resets_at")
        }
        out["pct"] = 0.0
        out["rolled"] = True
        if period_s is not None:
            new_ts = ts + (int((now - ts) // period_s) + 1) * period_s
            out["resets_at"] = datetime.fromtimestamp(new_ts, tz=timezone.utc).isoformat()
        return out

    projected = dict(usage)
    if "five_hour" in projected:
        projected["five_hour"] = roll(projected["five_hour"], None)
    if "seven_day" in projected:
        projected["seven_day"] = roll(projected["seven_day"], WEEK_S)
    scoped = projected.get("scoped")
    if isinstance(scoped, list):
        projected["scoped"] = [roll(s, WEEK_S) for s in scoped]
    return projected, rolled


@dataclass(frozen=True)
class Outlook:
    """What one account offers right now."""

    headroom: float | None  # binding (tightest window) headroom
    weekly_room: float | None  # room on the binding weekly window
    weekly_reset_ts: float | None  # that window's reset (None: unknown)
    urgency: float | None  # weekly_room / hours to weekly reset, %/h
    binding_label: str | None  # "5h", "7d" or a model name
    binding_reset_ts: float | None

    @property
    def usable(self) -> bool:
        return self.headroom is not None and self.headroom >= MIN_LANDING_HEADROOM_PCT


def _weekly_windows(
    usage: dict, models: Sequence[str]
) -> list[tuple[str, float, str | None]]:
    return [w for w in oauth.relevant_windows(usage, models) if w[0] != "5h"]


def outlook(
    usage: dict | str | None,
    models: Sequence[str],
    now: float,
) -> Outlook:
    """The account's :class:`Outlook` from a usage dict (sentinels → empty)."""
    projected, _ = project_resets(usage if isinstance(usage, dict) else None, now)
    if not isinstance(projected, dict):
        return Outlook(None, None, None, None, None, None)
    windows = oauth.relevant_windows(projected, models)
    if not windows:
        return Outlook(None, None, None, None, None, None)
    label, pct, resets_at = max(windows, key=lambda w: w[1])
    headroom = 100.0 - pct
    weekly = _weekly_windows(projected, models)
    weekly_room = weekly_reset_ts = urgency = None
    if weekly:
        _wl, wpct, wreset = max(weekly, key=lambda w: w[1])
        weekly_room = max(0.0, 100.0 - wpct)
        weekly_reset_ts = parse_reset_ts(wreset)
        hours = (
            (weekly_reset_ts - now) / 3600.0
            if weekly_reset_ts is not None
            else WEEK_S / 3600.0
        )
        urgency = weekly_room / max(MIN_HOURS, hours)
    return Outlook(
        headroom=headroom,
        weekly_room=weekly_room,
        weekly_reset_ts=weekly_reset_ts,
        urgency=urgency,
        binding_label=label,
        binding_reset_ts=parse_reset_ts(resets_at),
    )


def landable(o: Outlook, threshold: float | None) -> bool:
    """Usable AND below the switch threshold (the engine's landing gate):
    landing above it would only switch straight back out."""
    if not o.usable:
        return False
    if threshold is None or o.headroom is None:
        return True
    return 100.0 - o.headroom < threshold


def sort_key(o: Outlook, ok: bool | None = None) -> tuple:
    """Ascending sort key: landable (``ok``, default ``o.usable``) first, then
    the most perishable quota, with the most headroom breaking ties."""
    headroom = -(o.headroom if o.headroom is not None else -1e9)
    return (0 if (o.usable if ok is None else ok) else 1, -(o.urgency or 0.0), headroom)


def beats(candidate: Outlook, active: Outlook) -> bool:
    """Below the threshold: is ``candidate`` clearly worth moving to?"""
    if not candidate.usable or candidate.urgency is None:
        return False
    current = active.urgency or 0.0
    return (
        candidate.urgency >= current * URGENCY_RATIO
        and candidate.urgency - current >= MIN_URGENCY_GAIN
    )


def _scored(
    accounts: Mapping[str, dict | str | None],
    models: Sequence[str],
    now: float,
    exclude: Iterable[str],
    threshold: float | None,
) -> list[tuple[str, Outlook, bool]]:
    skip = set(exclude)
    scored = []
    for num, usage in accounts.items():
        if num in skip:
            continue
        o = outlook(usage, models, now)
        ok = landable(o, threshold)
        scored.append((sort_key(o, ok), num, o, ok))
    scored.sort(key=lambda t: t[0])
    return [(num, o, ok) for _key, num, o, ok in scored]


def rank(
    accounts: Mapping[str, dict | str | None],
    models: Sequence[str],
    now: float,
    exclude: Iterable[str] = (),
    threshold: float | None = None,
) -> list[tuple[str, Outlook]]:
    """Every account, best pick first. ``accounts`` maps number → usage.
    Accounts that cannot be landed on (unreadable, at a limit, or past the
    switch ``threshold``) sort last."""
    return [(num, o) for num, o, _ in _scored(accounts, models, now, exclude, threshold)]


def best(
    accounts: Mapping[str, dict | str | None],
    models: Sequence[str],
    now: float,
    exclude: Iterable[str] = (),
    threshold: float | None = None,
) -> tuple[str, Outlook] | None:
    """The recommended account, or None when nothing can be landed on."""
    ranked = _scored(accounts, models, now, exclude, threshold)
    if ranked and ranked[0][2]:
        return ranked[0][0], ranked[0][1]
    return None


def snapshot_pick(
    accounts: Iterable,
    models: Sequence[str],
    now: float,
    threshold: float | None = None,
) -> tuple[str | None, dict[str, Outlook]]:
    """``(best pick, every account's outlook)`` for a UI snapshot.

    ``accounts`` are :class:`~claude_swap.models.AccountSnapshot` rows. Only
    accounts in rotation (OAuth, switchable, not disabled, readable usage)
    can be the pick; every account gets an outlook for display. Uses the last
    good reading even when it is old: the UI marks staleness itself.
    """
    outlooks: dict[str, Outlook] = {}
    eligible: dict[str, dict] = {}
    for acc in accounts:
        usage = None if acc.usage.sentinel else acc.usage.last_good
        outlooks[acc.number] = outlook(usage, models, now)
        if (
            acc.kind == "oauth"
            and acc.switchable
            and not acc.disabled
            and isinstance(usage, dict)
        ):
            eligible[acc.number] = usage
    pick = best(eligible, models, now, threshold=threshold)
    return (pick[0] if pick else None), outlooks


def format_duration(seconds: float) -> str:
    """``"2d 4h"`` / ``"3h 12m"`` / ``"14m"`` — the countdown format every
    surface uses (matches :func:`oauth.format_reset`)."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def reason(o: Outlook, now: float) -> str:
    """One-line why: ``"62% left this week · resets in 1d 4h"``."""
    if o.headroom is None:
        return "usage unknown"
    if not o.usable:
        limit = f"{o.binding_label} limit"
        if o.binding_reset_ts is not None and o.binding_reset_ts > now:
            return f"{limit} · back in {format_duration(o.binding_reset_ts - now)}"
        return limit
    parts = []
    if o.weekly_room is not None:
        parts.append(f"{o.weekly_room:.0f}% left this week")
    if o.weekly_reset_ts is not None and o.weekly_reset_ts > now:
        parts.append(f"resets in {format_duration(o.weekly_reset_ts - now)}")
    if o.binding_label == "5h" and o.weekly_room is not None and o.headroom < o.weekly_room:
        parts.append(f"5h {o.headroom:.0f}% left")
    return " · ".join(parts) or f"{o.headroom:.0f}% left"
