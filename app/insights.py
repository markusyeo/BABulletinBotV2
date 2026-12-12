"""The maintainer's report: /stats on demand, and every Sunday at 21:00 on its own.

It answers three questions, in this order:
1. Does anything need attention? (reach dropped, errors, slow replies)
2. How did Sunday go? (people, not command counts: who got which file, which gathering, when)
3. Are people sticking with it, and is the bot healthy?

People are counted from `deliveries` (one row per file that reached someone). Those rows start the
day this report was introduced; until a Sunday has them, the Sunday section falls back to the
older per-day command counter.
"""

import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.metrics import ADMIN_ACTIONS
from app.services.users import DAY_SECONDS, UserStore, get_store

FILE_NAMES = {"bulletin": "Bulletin", "outline": "Outline (PDF)", "outline_doc": "Outline (Word)",
              "songbook": "Songbook", "ebook": "E-reader files"}
NON_FILE_COMMANDS = {"start", "help", "report", "ebook", "refresh", "stats", "announce"}
USUAL_SUNDAYS = 4
BUCKET_MINUTES = 20
REACH_DROP_ALERT = 0.30
SLOW_P95_MS = 5000
REGULAR_INTERACTIONS = 4
DRIFT_DAYS = 21


@dataclass
class Sunday:
    day: date
    complete: bool
    tracked: bool                       # deliveries exist for this Sunday
    people: int = 0
    usual_people: float | None = None
    files: list[tuple[str, int, list[tuple[str, int]]]] = field(default_factory=list)
    busiest: tuple[str, int] | None = None
    legacy_requests: int = 0
    usual_legacy_requests: float | None = None
    returned: tuple[int, int] | None = None   # (came back, got a file the Sunday before)


@dataclass
class Health:
    requests: int = 0
    failed: int = 0
    worst_failing: str | None = None
    median_ms: int | None = None
    p95_ms: int | None = None
    slowest: tuple[str, int] | None = None    # (action, p95 ms)
    cached_share: float | None = None


@dataclass
class Insights:
    sunday: Sunday
    since_sunday_people: int | None
    health: Health
    totals: dict
    new_this_week: int
    drifting: int
    alerts: list[str]


def weekly_report(store: UserStore | None = None, now: float | None = None) -> str:
    return format_report(build_insights(store or get_store(), now))


def build_insights(store: UserStore, now: float | None = None) -> Insights:
    tz = ZoneInfo(os.getenv("TIMEZONE", "Asia/Singapore"))
    now = int(now if now is not None else datetime.now(tz).timestamp())
    today = datetime.fromtimestamp(now, tz).date()
    sunday_day = today - timedelta(days=(today.weekday() + 1) % 7)

    def start_of(day: date) -> int:
        return int(datetime(day.year, day.month, day.day, tzinfo=tz).timestamp())

    sunday = _sunday(store, sunday_day, start_of, tz, now)
    since = None
    tracking_started = store.query("SELECT MIN(ts) FROM deliveries")[0][0] is not None
    if today != sunday_day and tracking_started:
        since = _people(store, start_of(sunday_day + timedelta(days=1)), now + 1)

    health = _health(store, now - 7 * DAY_SECONDS, now + 1)
    totals = store.stats(now=now)
    week_start = start_of(sunday_day - timedelta(days=6))
    new_this_week = store.query("SELECT COUNT(*) FROM users WHERE first_seen >= ?", week_start)[0][0]
    drifting = store.query(
        "SELECT COUNT(*) FROM users WHERE interactions >= ? AND last_seen < ? AND last_seen >= ?",
        REGULAR_INTERACTIONS, now - DRIFT_DAYS * DAY_SECONDS, now - 90 * DAY_SECONDS,
    )[0][0]
    insights = Insights(sunday, since, health, totals, new_this_week, drifting, [])
    insights.alerts = _alerts(insights)
    return insights


def _sunday(store: UserStore, day: date, start_of, tz, now: int) -> Sunday:
    start, end = start_of(day), start_of(day + timedelta(days=1))
    # Sunday counts as done in the evening, once the gatherings are long over.
    complete = now >= start + 20 * 3600
    people = _people(store, start, end)
    result = Sunday(day=day, complete=complete, tracked=people > 0, people=people)

    previous = [day - timedelta(days=7 * k) for k in range(1, USUAL_SUNDAYS + 1)]
    tracked_before = [p for p in (_people(store, start_of(d), start_of(d + timedelta(days=1))) for d in previous) if p]
    if len(tracked_before) >= 2:
        result.usual_people = sum(tracked_before) / len(tracked_before)

    legacy = [_legacy_requests(store, d) for d in [day] + previous]
    result.legacy_requests = legacy[0]
    earlier = [count for count in legacy[1:] if count]
    if len(earlier) >= 2:
        result.usual_legacy_requests = sum(earlier) / len(earlier)

    if not result.tracked:
        return result

    by_file: dict[str, int] = dict(store.query(
        "SELECT file, COUNT(DISTINCT user_id) FROM deliveries WHERE ts >= ? AND ts < ? GROUP BY file", start, end))
    variants: dict[str, list[tuple[str, int]]] = {}
    for file, variant, count in store.query(
        "SELECT file, variant, COUNT(DISTINCT user_id) FROM deliveries WHERE ts >= ? AND ts < ? "
        "GROUP BY file, variant ORDER BY 3 DESC", start, end,
    ):
        variants.setdefault(file, []).append((variant or "", count))
    result.files = sorted(
        ((file, count, [v for v in variants.get(file, []) if v[0]]) for file, count in by_file.items()),
        key=lambda item: (-item[1], item[0]),
    )

    buckets: dict[int, set] = {}
    for ts, user_id in store.query("SELECT ts, user_id FROM deliveries WHERE ts >= ? AND ts < ?", start, end):
        local = datetime.fromtimestamp(ts, tz)
        buckets.setdefault((local.hour * 60 + local.minute) // BUCKET_MINUTES, set()).add(user_id)
    if buckets:
        bucket, users = max(buckets.items(), key=lambda item: (len(item[1]), -item[0]))
        result.busiest = (_window(bucket * BUCKET_MINUTES, BUCKET_MINUTES), len(users))

    before_start, before_end = start_of(day - timedelta(days=7)), start
    before = {row[0] for row in store.query(
        "SELECT DISTINCT user_id FROM deliveries WHERE ts >= ? AND ts < ?", before_start, before_end)}
    if before:
        now_users = {row[0] for row in store.query(
            "SELECT DISTINCT user_id FROM deliveries WHERE ts >= ? AND ts < ?", start, end)}
        result.returned = (len(before & now_users), len(before))
    return result


def _people(store: UserStore, start: int, end: int) -> int:
    return store.query("SELECT COUNT(DISTINCT user_id) FROM deliveries WHERE ts >= ? AND ts < ?", start, end)[0][0]


def _legacy_requests(store: UserStore, day: date) -> int:
    rows = store.query("SELECT command, count FROM command_usage WHERE day = ?", day.isoformat())
    return sum(count for command, count in rows if command not in NON_FILE_COMMANDS)


def _health(store: UserStore, start: int, end: int) -> Health:
    rows = [
        (action, ms, ok) for action, ms, ok in store.query(
            "SELECT action, ms, ok FROM requests WHERE ts >= ? AND ts < ?", start, end)
        if action not in ADMIN_ACTIONS
    ]
    health = Health(requests=len(rows), failed=sum(1 for _, _, ok in rows if not ok))
    if rows:
        times = sorted(ms for _, ms, _ in rows)
        health.median_ms, health.p95_ms = _percentile(times, 50), _percentile(times, 95)
        by_action: dict[str, list[int]] = {}
        for action, ms, _ in rows:
            by_action.setdefault(action, []).append(ms)
        candidates = [(action, _percentile(sorted(v), 95)) for action, v in by_action.items() if len(v) >= 5]
        if candidates:
            health.slowest = max(candidates, key=lambda item: item[1])
        failing: dict[str, int] = {}
        for action, _, ok in rows:
            if not ok:
                failing[action] = failing.get(action, 0) + 1
        if failing:
            health.worst_failing = max(failing.items(), key=lambda item: item[1])[0]
    how = store.query("SELECT how, COUNT(*) FROM deliveries WHERE ts >= ? AND ts < ? GROUP BY how", start, end)
    total = sum(count for _, count in how)
    if total:
        health.cached_share = sum(count for kind, count in how if kind == "cached") / total
    return health


def _alerts(insights: Insights) -> list[str]:
    alerts = []
    sunday, health = insights.sunday, insights.health
    if sunday.complete and sunday.usual_people and sunday.people < sunday.usual_people * (1 - REACH_DROP_ALERT):
        alerts.append(
            f"Fewer people than usual got a file on Sunday ({sunday.people}, usually {sunday.usual_people:.0f}). "
            "Worth checking the Linktree links and the outline folder."
        )
    if health.failed >= 3 and health.failed / max(health.requests, 1) >= 0.05:
        alerts.append(
            f"{health.failed} of {health.requests} requests in the last 7 days ended in an error, "
            f"mostly {health.worst_failing}. See the logs."
        )
    if health.requests >= 20 and health.p95_ms and health.p95_ms > SLOW_P95_MS:
        alerts.append(f"Replies were slow: 1 in 20 took over {health.p95_ms / 1000:.1f} s.")
    return alerts


def format_report(insights: Insights) -> str:
    sunday, health, totals = insights.sunday, insights.health, insights.totals
    lines = []
    if insights.alerts:
        lines += ["Needs attention"] + [f"⚠️ {alert}" for alert in insights.alerts]
    else:
        lines.append("✅ Nothing needs attention.")

    heading = f"Sunday {sunday.day.day} {sunday.day:%b}" + ("" if sunday.complete else " (so far)")
    lines += ["", heading]
    if sunday.tracked:
        lines.append(f"{_people_count(sunday.people)} got a file{_versus(sunday.people, sunday.usual_people)}.")
        for file, count, variants in sunday.files:
            name = FILE_NAMES.get(file, f"/{file}")
            split = f" ({', '.join(f'{label} {n}' for label, n in variants)})" if len(variants) > 1 else ""
            lines.append(f"• {name}: {count}{split}")
        if sunday.busiest:
            window, count = sunday.busiest
            lines.append(f"Busiest: {window}, {_people_count(count)}.")
    elif sunday.legacy_requests:
        lines.append(
            f"{sunday.legacy_requests} file requests{_versus(sunday.legacy_requests, sunday.usual_legacy_requests)}. "
            "Who got which file is counted from the next Sunday on."
        )
    else:
        lines.append("No files were requested.")
    if insights.since_sunday_people is not None:
        lines.append(f"Since then: {_people_count(insights.since_sunday_people)} got a file.")

    lines += ["", "People"]
    if sunday.returned:
        back, before = sunday.returned
        lines.append(f"{back} of the {before} from the Sunday before came back ({back / before:.0%}).")
    lines.append(f"New this week: {insights.new_this_week}.")
    lines.append(f"Active: {totals['active_7d']} in the last 7 days, {totals['active_30d']} in 30 days, "
                 f"{totals['total']} ever.")
    if insights.drifting:
        lines.append(f"{insights.drifting} regulars (used it {REGULAR_INTERACTIONS}+ times) haven't been back "
                     f"for {DRIFT_DAYS // 7}+ weeks.")
    lines.append(f"Reachable by /announce: {totals['reachable']}"
                 + (f" ({totals['blocked']} blocked the bot)." if totals["blocked"] else "."))

    lines += ["", "Bot health, last 7 days"]
    if health.requests:
        failed = f", {health.failed} failed" if health.failed else ", none failed"
        lines.append(f"{health.requests} requests{failed}.")
        lines.append(f"Reply time: half under {_seconds(health.median_ms)}, 19 in 20 under {_seconds(health.p95_ms)}.")
        if health.slowest:
            action, p95 = health.slowest
            lines.append(f"Slowest: {action} (19 in 20 under {_seconds(p95)}).")
        if health.cached_share is not None:
            lines.append(f"Files resent instantly from cache: {health.cached_share:.0%}.")
    else:
        lines.append("No timed requests yet.")
    return "\n".join(lines)


def _people_count(n: int) -> str:
    return f"{n} person" if n == 1 else f"{n} people"


def _versus(value: int, usual: float | None) -> str:
    if not usual:
        return ""
    change = (value - usual) / usual
    if abs(change) < 0.05:
        return f" (about usual, {usual:.0f})"
    return f" ({'up' if change > 0 else 'down'} {abs(change):.0%} on the usual {usual:.0f})"


def _percentile(sorted_values: list[int], pct: int) -> int:
    index = max(0, min(len(sorted_values) - 1, -(-pct * len(sorted_values) // 100) - 1))
    return sorted_values[index]


def _seconds(ms: int | None) -> str:
    return "?" if ms is None else f"{ms / 1000:.1f} s"


def _window(start_minute: int, length: int) -> str:
    def clock(minute: int) -> str:
        hour, minute = divmod(minute % (24 * 60), 60)
        return f"{(hour - 1) % 12 + 1}:{minute:02d}{'am' if hour < 12 else 'pm'}"
    return f"{clock(start_minute)}–{clock(start_minute + length)}"
