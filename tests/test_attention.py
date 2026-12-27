"""Tests for factory/attention.py: open loops, review failures and the poll timer. Pure."""

from factory import attention


def state(units=(), asks=(), stations=None, reviews=()):
    """Return a minimal state in the shape ledger.load gives."""
    return {"units": list(units), "asks": list(asks), "stations": stations or {},
            "reviews": list(reviews)}


def unit(uid, st="ready", needs=(), reason=None, title=None):
    return {"id": uid, "state": st, "needs": list(needs), "stopped_reason": reason,
            "title": title or uid.title()}


def ask(aid, st, kind="approve", uid=None, title="Title"):
    return {"id": aid, "state": st, "kind": kind, "unit": uid, "title": title}


def review(seq, seq_seen, ok=True):
    return {"seq": seq, "seq_seen": seq_seen, "ok": ok}


def test_clean_state_gives_no_loops():
    assert attention.open_loops(state()) == []
    assert attention.open_loops(state(units=[unit("a", "done")], reviews=[review(3, 2)])) == []


def test_answered_text_ask_is_a_loop():
    s = state(asks=[ask("q", "answered", kind="text", title="Name?")])
    assert attention.open_loops(s) == [
        {"kind": "answered", "id": "q", "text": "Answer to Name? is ready: act on it"}]


def test_answered_ask_for_stopped_unit_is_a_loop_and_hides_the_stop():
    s = state(units=[unit("a", "stopped", reason="boom")],
              asks=[ask("q", "answered", uid="a")])
    assert [loop["kind"] for loop in attention.open_loops(s)] == ["answered"]


def test_answered_approve_ask_for_working_unit_is_not_listed():
    s = state(units=[unit("a", "ready")], asks=[ask("q", "answered", uid="a")])
    assert attention.open_loops(s) == []


def test_stopped_unit_is_a_loop():
    s = state(units=[unit("a", "stopped", reason="tests fail", title="Glue the frame")])
    assert attention.open_loops(s) == [
        {"kind": "stopped", "id": "a", "text": '"Glue the frame" is stopped: tests fail'}]


def test_stopped_reason_starts_in_lower_case():
    s = state(units=[unit("a", "stopped", reason="Attempts used up", title="Glue the frame")])
    assert attention.open_loops(s)[0]["text"] == '"Glue the frame" is stopped: attempts used up'


def test_stopped_unit_with_open_ask_is_not_listed():
    s = state(units=[unit("a", "stopped", reason="x")], asks=[ask("q", "open", uid="a")])
    assert attention.open_loops(s) == []


def test_user_paused_station_is_not_listed_and_conveyor_paused_is():
    user = state(stations={"build": {"paused": True, "reason": "maint", "by": "user"}})
    assert attention.open_loops(user) == []
    conveyor = state(stations={"build": {"paused": True, "reason": "3 fails", "by": "conveyor"}})
    assert attention.open_loops(conveyor) == [
        {"kind": "paused", "id": "build", "text": "Station build is paused by the conveyor: 3 fails"}]


def test_dead_need_names_the_dropped_unit():
    s = state(units=[unit("gone", "dropped", title="Old hinge"),
                     unit("b", "blocked", needs=["unit:gone"], title="Frame")])
    assert attention.open_loops(s) == [
        {"kind": "dead-need", "id": "b",
         "text": '"Frame" needs dropped unit "Old hinge", so it can never start'}]


def test_dropped_need_of_a_done_unit_is_not_listed():
    s = state(units=[unit("gone", "dropped"), unit("b", "done", needs=["unit:gone"])])
    assert attention.open_loops(s) == []


def test_review_failed_is_a_loop_only_for_the_last_review():
    failed = state(reviews=[review(2, 1, ok=False)])
    assert attention.open_loops(failed) == [
        {"kind": "review-failed", "id": "review",
         "text": "The last review failed: its summary says why."}]
    recovered = state(reviews=[review(2, 1, ok=False), review(4, 3, ok=True)])
    assert attention.open_loops(recovered) == []


def test_loops_come_in_kind_order_then_ledger_order():
    s = state(units=[unit("s1", "stopped", reason="r"), unit("s2", "stopped", reason="r")],
              asks=[ask("q", "answered", kind="text")],
              stations={"b": {"paused": True, "reason": "x", "by": "conveyor"}},
              reviews=[review(2, 1, ok=False)])
    assert [(loop["kind"], loop["id"]) for loop in attention.open_loops(s)] == [
        ("answered", "q"), ("stopped", "s1"), ("stopped", "s2"), ("paused", "b"),
        ("review-failed", "review")]


def test_text_is_one_line_under_160_characters():
    long = "x" * 400
    s = state(units=[unit("a", "stopped", reason=long + "\nmore")])
    text = attention.open_loops(s)[0]["text"]
    assert len(text) < 160 and "\n" not in text


def test_review_failures_counts_trailing_failures_only():
    assert attention.review_failures(state()) == 0
    s = state(reviews=[review(2, 1, ok=False), review(4, 3, ok=True), review(6, 5, ok=False),
                       review(8, 7, ok=False)])
    assert attention.review_failures(s) == 2


def test_poll_waits_every_s_without_trailing_quiet_reviews():
    s = state(reviews=[review(5, 4), review(9, 8)])
    assert attention.next_poll_s(s, 1200, 14400) == 1200


def test_failed_reviews_wait_60_seconds_doubled_per_trailing_failure():
    one = state(reviews=[review(5, 4, ok=False)])
    assert attention.next_poll_s(one, 1200, 14400) == 120
    two = state(reviews=[review(5, 4), review(6, 5, ok=False), review(7, 6, ok=False)])
    assert attention.next_poll_s(two, 1200, 14400) == 240
    assert attention.next_poll_s(two, 1200, 200) == 200
    many = state(reviews=[review(n, n - 1, ok=False) for n in range(1, 12)])
    assert attention.next_poll_s(many, 1200, 200000) == 60 * 2 ** 11
    assert attention.next_poll_s(many, 200000, 14400) == 14400


def test_failed_reviews_double_until_they_reach_max_every_s():
    seven = state(reviews=[review(n, n - 1, ok=False) for n in range(1, 8)])
    assert attention.next_poll_s(seven, 1200, 14400) == 60 * 2 ** 7 == 7680
    eight = state(reviews=[review(n, n - 1, ok=False) for n in range(1, 9)])
    assert attention.next_poll_s(eight, 1200, 14400) == 14400
    nine = state(reviews=[review(n, n - 1, ok=False) for n in range(1, 10)])
    assert attention.next_poll_s(nine, 1200, 14400) == 14400


def test_next_poll_s_is_never_under_60_seconds():
    assert attention.next_poll_s(state(), 0, 14400) >= 60
    assert attention.next_poll_s(state(), 1, 14400) >= 60
    chain = [review(3, 2), review(4, 3), review(5, 4)]
    assert attention.next_poll_s(state(reviews=chain), 0, 14400) >= 60
    assert attention.next_poll_s(state(reviews=chain), 1, 14400) >= 60


def test_one_quiet_review_doubles_once():
    # (6, seen 5) follows review seq 5 and saw nothing new: quiet, so one doubling
    s = state(reviews=[review(5, 4), review(6, 5)])
    assert attention.next_poll_s(s, 1200, 14400) == 2400


def test_each_quiet_review_doubles_and_the_cap_holds():
    chain = [review(3, 2), review(4, 3), review(5, 4), review(6, 5)]
    # the first review has no predecessor, so only the three after it are quiet
    assert attention.next_poll_s(state(reviews=chain), 100, 100000) == 800
    assert attention.next_poll_s(state(reviews=chain), 100, 500) == 500
    assert attention.next_poll_s(state(reviews=chain[:2]), 100, 100000) == 200


def test_a_changed_review_ends_the_doubling_run():
    s = state(reviews=[review(3, 2), review(4, 3), review(7, 6)])
    assert attention.next_poll_s(s, 100, 100000) == 100
    s = state(reviews=[review(3, 2), review(4, 3), review(7, 6), review(8, 7)])
    assert attention.next_poll_s(s, 100, 100000) == 200
