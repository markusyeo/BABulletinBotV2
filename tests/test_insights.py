import asyncio
from datetime import datetime
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from app import metrics
from app.insights import build_insights, format_report
from app.services.users import UserStore

TZ = ZoneInfo("Asia/Singapore")


def _ts(month, day, hour=9, minute=0):
    return datetime(2026, month, day, hour, minute, tzinfo=TZ).timestamp()


def _store(tmp_path):
    return UserStore(str(tmp_path / "users.db"))


def _sunday(store, month, day, users, gathering_for=lambda u: "2pm" if u % 3 == 0 else "8.30/10.45am"):
    for u in users:
        store.log_delivery(u, "bulletin", gathering_for(u), "cached", now=_ts(month, day, 8, 30 + u % 20))
        store.log_request(u, "/bulletin", 300, True, now=_ts(month, day, 8, 30 + u % 20))


def test_counts_people_not_commands_and_splits_gatherings(tmp_path):
    store = _store(tmp_path)
    _sunday(store, 11, 29, range(1, 41))
    _sunday(store, 12, 6, range(1, 41))
    _sunday(store, 12, 13, range(11, 51))
    store.log_delivery(11, "bulletin", "2pm", "cached", now=_ts(12, 13, 10))  # same person twice

    insights = build_insights(store, now=_ts(12, 13, 21))
    sunday = insights.sunday
    assert (sunday.people, sunday.usual_people, sunday.returned) == (40, 40, (30, 40))
    bulletin = sunday.files[0]
    assert bulletin[0] == "bulletin" and bulletin[1] == 40
    assert dict(bulletin[2]) == {"8.30/10.45am": 27, "2pm": 14}
    report = format_report(insights)
    assert "40 people got a file (about usual, 40)" in report
    assert "30 of the 40 from the Sunday before came back (75%)" in report
    assert "✅ Nothing needs attention." in report


def test_alerts_on_a_quiet_sunday_and_on_errors(tmp_path):
    store = _store(tmp_path)
    for day in (22, 29):
        _sunday(store, 11, day, range(1, 51))
    _sunday(store, 12, 6, range(1, 51))
    _sunday(store, 12, 13, range(1, 21))
    for u in range(5):
        store.log_request(u, "/outline", 9000, False, now=_ts(12, 13, 9))

    report = format_report(build_insights(store, now=_ts(12, 13, 21)))
    assert "Fewer people than usual got a file on Sunday (20, usually 50)" in report
    assert "5 of 25 requests in the last 7 days ended in an error, mostly /outline" in report


def test_no_reach_alert_while_sunday_is_still_going(tmp_path):
    store = _store(tmp_path)
    for month, day in ((11, 22), (11, 29), (12, 6)):
        _sunday(store, month, day, range(1, 51))
    _sunday(store, 12, 13, range(1, 6))
    insights = build_insights(store, now=_ts(12, 13, 9, 30))
    assert not insights.sunday.complete and insights.alerts == []
    assert "Sunday 13 Dec (so far)" in format_report(insights)


def test_falls_back_to_command_counts_before_tracking(tmp_path):
    store = _store(tmp_path)
    for day, count in (("2026-11-22", 60), ("2026-11-29", 60), ("2026-12-06", 45)):
        for _ in range(count):
            store.record(1, "Ann", None, private=True, command="bulletin", now=datetime.fromisoformat(day).replace(hour=9, tzinfo=TZ).timestamp())
    report = format_report(build_insights(store, now=_ts(12, 9, 12)))
    assert "Sunday 6 Dec" in report
    assert "45 file requests (down 25% on the usual 60)" in report
    assert "Since then" not in report


def test_admin_commands_do_not_count_towards_speed(tmp_path):
    store = _store(tmp_path)
    store.log_request(1, "/refresh", 15000, True, now=_ts(12, 12))
    store.log_request(1, "/bulletin", 400, True, now=_ts(12, 12))
    health = build_insights(store, now=_ts(12, 13, 21)).health
    assert (health.requests, health.p95_ms) == (1, 400)


def test_tracked_handler_records_time_failure_and_delivery(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(metrics, "get_store", lambda: store)

    async def handler(update, context):
        metrics.delivered("bulletin", "2pm", "cached")
        metrics.failed()

    update = NS(effective_user=NS(id=7), message=NS(text="/bulletin@BABot", date=None), callback_query=None)
    asyncio.run(metrics.tracked(handler)(update, None))
    assert store.query("SELECT user_id, action, ok FROM requests") == [(7, "/bulletin", 0)]
    assert store.query("SELECT user_id, file, variant, how FROM deliveries") == [(7, "bulletin", "2pm", "cached")]

    metrics.delivered("bulletin")  # outside a request (the warm-up): not counted
    assert len(store.query("SELECT * FROM deliveries")) == 1


def test_button_names_are_readable():
    tap = NS(message=None, callback_query=NS(data="pk|b|bulletin_2pm"))
    assert metrics.action_name(tap) == "bulletin: gathering"
    assert metrics.action_name(NS(message=None, callback_query=NS(data="an|ok|1234"))) == "announce: button"
