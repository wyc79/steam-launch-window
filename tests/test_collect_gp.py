from datetime import date, datetime, timedelta, timezone

import pytest

from pipeline import collect_gp as cg
from pipeline import storage
from pipeline.http import HTTPStatusError, RateLimited

TODAY = date(2026, 10, 20)
NOW = datetime(2026, 10, 20, 19, tzinfo=timezone.utc)
POLICY = cg.Policy()


def launched(appid, launch_date, *, reviews=20, free=0, launch_type="full"):
    return {"appid": str(appid), "launch_date": launch_date, "is_free": str(free),
            "launch_type": launch_type, "reviews_total_now": str(reviews)}


def upcoming(appid, precision="day", date_end="2026-11-10", rank=""):
    return {"appid": str(appid), "precision": precision, "date_end": date_end if precision != "unknown" else "",
            "wishlist_rank": str(rank)}


def pulled(appid, kind, when, observed=None, status="ok"):
    return {(kind, appid): {"appid": str(appid), "kind": kind, "last_pulled": when, "status": status,
                            "last_observed_at": observed or when, "points": "5"}}


def jobs(snapshot=(), history=(), state=None):
    return [(j.priority, j.kind, j.appid) for j in cg.plan(list(snapshot), list(history), state or {}, TODAY, POLICY)]


# -- planning ----------------------------------------------------------------

def test_post_launch_followers_pull_after_8_days():
    assert jobs(history=[launched(1, "2026-10-13")]) == []                  # day 7
    assert jobs(history=[launched(1, "2026-10-12")]) == [(1, "followers", 1)]  # day 8


def test_post_launch_followers_put_paid_launches_first():
    hist = [launched(1, "2026-09-01", free=1), launched(2, "2026-09-10"),
            launched(3, "2026-08-30", launch_type="ea_exit")]   # paid, but counted like the backfill: not paid
    assert [a for p, _, a in jobs(history=hist) if p == 1] == [2, 3, 1]   # then oldest launch first


def test_post_launch_pull_happens_once_and_catches_up_for_60_days():
    done = pulled(1, "followers", "2026-10-20T19:00:00+00:00")
    assert jobs(history=[launched(1, "2026-10-12")], state=done) == []
    before_launch = pulled(1, "followers", "2026-08-01T19:00:00+00:00")
    def followers(history, state):
        return [j for j in jobs(history=history, state=state) if j[1] == "followers"]
    assert followers([launched(1, "2026-08-25")], before_launch) == [(1, "followers", 1)]  # day 56
    assert followers([launched(1, "2026-08-20")], before_launch) == []  # day 61: past the window


def test_players_seek_to_day_31_at_any_age_since_the_backfill_start():
    got = {(j.kind, j.appid): j for j in cg.plan([], [launched(1, "2026-09-18"), launched(2, "2026-09-19"),
                                                      launched(3, "2025-01-10"), launched(4, "2024-03-01")], {}, TODAY, POLICY)}
    assert got[("players", 1)].until == datetime(2026, 10, 19, tzinfo=timezone.utc)   # day 32
    assert got[("players", 1)].since == datetime(2026, 9, 17, tzinfo=timezone.utc)
    assert ("players", 2) not in got                                                  # day 31
    assert ("players", 3) in got                                                      # old, never pulled
    assert ("players", 4) not in got                                                  # before 2024-03-15


def test_old_players_with_no_data_wait_but_failed_requests_retry():
    old = launched(1, "2025-01-10")
    nodata = {("players", 1): {"appid": "1", "kind": "players", "status": "ok", "tries": "1", "points": "0",
                               "last_pulled": "2026-09-01T19:00:00+00:00", "last_tried": "2026-09-01T19:00:00+00:00",
                               "last_observed_at": ""}}
    assert ("players", 1) not in {(j.kind, j.appid) for j in cg.plan([], [old], nodata, TODAY, POLICY)}
    failed = {("players", 1): {**nodata[("players", 1)], "status": "error"}}
    assert ("players", 1) in {(j.kind, j.appid) for j in cg.plan([], [old], failed, TODAY, POLICY)}


def test_rows_from_the_old_policy_are_not_pulled_again():
    state = {**pulled(1, "players", "2026-09-20T19:00:00+00:00"), **pulled(1, "followers", "2026-08-30T19:00:00+00:00")}
    assert jobs(history=[launched(1, "2026-08-20")], state=state) == []


def test_refresh_before_pulls_launched_and_upcoming_games_once():
    policy = cg.Policy(refresh_before=date(2026, 10, 20))
    state = {**pulled(1, "followers", "2026-01-05T19:00:00+00:00"), **pulled(2, "followers", "2026-10-20T19:00:00+00:00"),
             **pulled(3, "followers", "2026-09-01T19:00:00+00:00")}
    got = {(j.kind, j.appid): j for j in cg.plan([upcoming(3)], [launched(1, "2025-12-01"), launched(2, "2025-12-01")],
                                                 state, TODAY, policy) if j.kind == "followers"}
    assert set(got) == {("followers", 1), ("followers", 3)}
    assert got[("followers", 1)].priority == 4
    assert got[("followers", 1)].since == datetime.fromisoformat("2026-01-05T19:00:00+00:00")
    assert jobs(history=[launched(1, "2025-12-01")], state=state) == [(0, "players", 1)]  # no refresh without the flag


def test_refresh_pulls_games_the_other_jobs_gave_up_on():
    row = {"appid": "1", "kind": "followers", "last_pulled": "2026-01-05T19:00:00+00:00",
           "last_tried": "2026-01-05T19:00:00+00:00", "status": "null", "last_observed_at": "", "points": "0",
           "tries": "5"}
    got = cg.plan([], [launched(1, "2025-12-01")], {("followers", 1): row}, TODAY, cg.Policy(refresh_before=TODAY))
    assert [(j.priority, j.kind) for j in got if j.kind == "followers"] == [(4, "followers")]


def test_a_failed_refresh_waits_like_other_failures():
    policy = cg.Policy(refresh_before=TODAY)
    # 1: launched, launch week in, so only job 4 applies; its refresh failed today
    failed = {"appid": "1", "kind": "followers", "status": "error", "tries": "1", "points": "50",
              "last_pulled": "2026-10-01T19:00:00+00:00", "last_tried": "2026-10-20T19:00:00+00:00",
              "last_observed_at": "2026-10-01T08:00:00+00:00"}
    # 2: upcoming, its last two pulls brought nothing, the last one yesterday
    nodata = {**failed, "appid": "2", "status": "null", "tries": "2", "last_pulled": "2026-10-19T19:00:00+00:00",
              "last_tried": "2026-10-19T19:00:00+00:00"}
    state = {("followers", 1): failed, ("followers", 2): nodata}

    def due(today):
        return [(j.priority, j.appid) for j in cg.plan([upcoming(2)], [launched(1, "2026-09-20")], state, today, policy)
                if j.kind == "followers"]
    assert due(TODAY) == []
    assert due(date(2026, 10, 21)) == [(2, 2), (4, 1)]


def test_interleave_gives_players_their_share_then_followers():
    hist = [launched(1, "2026-09-01"), launched(2, "2026-09-01"), launched(4, "2025-06-01"), launched(5, "2025-06-01")]
    state = {**pulled(5, "followers", "2026-01-05T19:00:00+00:00"), **pulled(5, "players", "2025-07-10T19:00:00+00:00")}
    todo = cg.plan([upcoming(9)], hist, state, TODAY, cg.Policy(refresh_before=TODAY))
    order = [(j.priority, j.kind, j.appid) for j in cg.interleave(todo, players_slots=1)]
    assert order == [(0, "players", 4), (1, "followers", 1), (1, "followers", 2), (2, "followers", 9),
                     (3, "followers", 4), (4, "followers", 5), (0, "players", 1), (0, "players", 2)]
    assert [j.kind for j in cg.interleave(todo, players_slots=0)] == ["followers"] * 5 + ["players"] * 3


def test_interleave_puts_resumes_first():
    state = {("followers", 9): {"appid": "9", "kind": "followers", "status": "partial", "points": "5", "tries": "0",
                                "last_pulled": "2026-10-19T19:00:00+00:00", "last_tried": "2026-10-19T19:00:00+00:00",
                                "last_observed_at": "2026-10-19T00:00:00+00:00", "resume_cursor": "2025-01-01T00:00:00Z",
                                "resume_before": "2025-01-02T00:00:00+00:00", "resume_since": ""}}
    todo = cg.interleave(cg.plan([], [launched(1, "2026-09-01")], state, TODAY, POLICY), players_slots=5)
    assert (todo[0].kind, todo[0].appid, todo[0].cursor) == ("followers", 9, "2025-01-01T00:00:00Z")


def test_upcoming_games_with_a_date_or_rank_refresh_every_60_days():
    snap = [upcoming(1), upcoming(2, "unknown"), upcoming(3, "unknown", rank=40), upcoming(4, "year", "2027-12-31"),
            upcoming(5, "day", "2025-01-01")]  # 5: date long past, a stale page
    assert sorted(jobs(snapshot=snap)) == [(2, "followers", 1), (2, "followers", 3), (2, "followers", 4)]
    recent = pulled(1, "followers", "2026-08-22T19:00:00+00:00")  # 59 days ago
    assert (2, "followers", 1) not in jobs(snapshot=snap, state=recent)
    old = pulled(1, "followers", "2026-08-21T19:00:00+00:00")     # 60 days ago
    assert (2, "followers", 1) in jobs(snapshot=snap, state=old)


def test_upcoming_order_never_pulled_first_then_soonest():
    snap = [upcoming(1, date_end="2026-12-01"), upcoming(2, date_end="2026-10-25"), upcoming(3, date_end="2026-11-01")]
    state = pulled(2, "followers", "2026-07-01T00:00:00+00:00")
    assert [a for _, _, a in jobs(snapshot=snap, state=state)] == [3, 1, 2]


def test_backfill_order_and_cutoff():
    hist = [launched(1, "2024-03-14"),                  # before follower history starts
            launched(2, "2025-01-01", reviews=5),       # group 1
            launched(3, "2024-06-01", reviews=50),      # group 0
            launched(4, "2025-06-01", reviews=50),      # group 0, newer
            launched(5, "2025-06-01", reviews=50, free=1),  # free: group 2
            launched(6, "2025-06-01", reviews=0)]       # group 2
    assert [a for p, _, a in jobs(history=hist) if p == 3] == [4, 3, 2, 5, 6]
    assert [a for p, _, a in jobs(history=hist, state=pulled(4, "followers", "2026-10-01T00:00:00+00:00"))
            if p == 3][0] == 3


def test_priorities_are_ordered_and_each_game_appears_once_per_kind():
    hist = [launched(1, "2026-10-12"), launched(2, "2025-06-01"), launched(4, "2025-06-01")]
    state = {**pulled(4, "followers", "2026-01-05T19:00:00+00:00"), **pulled(4, "players", "2025-07-10T19:00:00+00:00")}
    got = cg.plan([upcoming(3)], hist, state, TODAY, cg.Policy(refresh_before=TODAY))
    assert [(j.priority, j.kind, j.appid) for j in got] == [
        (0, "players", 2), (1, "followers", 1), (2, "followers", 3), (3, "followers", 2), (4, "followers", 4)]


# -- running -----------------------------------------------------------------

class FakeGP:
    """Fake HTTP client: per appid, a list of replies (dict or Exception), used in order."""

    def __init__(self, replies):
        self.replies = {k: list(v) for k, v in replies.items()}
        self.requests_made = 0
        self.calls = []

    def get_json(self, url, params=None):
        self.requests_made += 1
        appid = int(url.rsplit("/", 1)[1])
        self.calls.append((url, dict(params or {})))
        reply = self.replies[appid].pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def page(kind, *points, cursor=None):
    return {"history": [{kind: v, "added": t} for t, v in points], "nextCursor": cursor}


def job(appid, kind="followers", since=None, priority=2):
    return cg.Job(priority=priority, order=(), kind=kind, appid=appid, since=since)


def read_points(gp_dir, kind):
    return [r for f in sorted((gp_dir / kind).glob("*.csv.gz")) for r in storage.read_csv(f)]


def run(tmp_path, client, todo, state=None, budget=900, **kw):
    return cg.run(todo, client, "KEY", state if state is not None else {}, tmp_path, NOW, budget, **kw)


def test_run_writes_points_state_and_a_run_row(tmp_path):
    client = FakeGP({1: [page("followers", ("2026-10-20T10:00:00", 12), ("2026-10-19T10:00:00", 11))],
                     2: [page("followers")], 3: [HTTPStatusError(404, "u")]})
    state = {}
    stats = run(tmp_path, client, [job(1), job(2), job(3)], state)
    rows = sorted(read_points(tmp_path, "followers"), key=lambda r: r["observed_at"])  # parts keep fetch order
    assert [(r["appid"], r["followers"], r["observed_at"]) for r in rows] == [
        ("1", "11", "2026-10-19T10:00:00+00:00"), ("1", "12", "2026-10-20T10:00:00+00:00")]
    assert {k: v["status"] for k, v in state.items()} == {
        ("followers", 1): "ok", ("followers", 2): "null", ("followers", 3): "not_in_dataset"}
    saved = storage.read_csv(tmp_path / "state.csv")
    assert {r["appid"]: r["last_observed_at"] for r in saved}["1"] == "2026-10-20T10:00:00+00:00"
    assert stats["requests"] == 3 and stats["stopped"] == "done"
    run_row = storage.read_csv(tmp_path / "runs.csv")[0]
    assert (run_row["date"], run_row["requests"], run_row["points"]) == ("2026-10-20", "3", "2")


def test_run_stops_at_the_budget(tmp_path):
    client = FakeGP({i: [page("followers", ("2026-10-20T10:00:00", i))] for i in range(1, 6)})
    stats = run(tmp_path, client, [job(i) for i in range(1, 6)], budget=3)
    assert stats["requests"] == 3 and stats["stopped"] == "budget"


def test_run_counts_requests_already_made_today(tmp_path):
    storage.write_csv(tmp_path / "runs.csv", [{"date": "2026-10-20", "started_at": "x", "requests": 899}],
                      cg.RUN_FIELDS)
    client = FakeGP({1: [page("followers", ("2026-10-20T10:00:00", 1))], 2: [page("followers")]})
    stats = run(tmp_path, client, [job(1), job(2)], budget=900)
    assert stats["requests"] == 1 and stats["stopped"] == "budget"


def test_run_stops_on_rate_limit_and_keeps_what_it_got(tmp_path):
    client = FakeGP({1: [page("followers", ("2026-10-20T10:00:00", 7))], 2: [RateLimited("u")], 3: [page("followers")]})
    state = {}
    stats = run(tmp_path, client, [job(1), job(2), job(3)], state)
    assert stats["stopped"] == "rate_limited" and set(state) == {("followers", 1)}
    assert len(read_points(tmp_path, "followers")) == 1


def test_run_skips_a_failing_game_and_leaves_it_due(tmp_path):
    client = FakeGP({1: [HTTPStatusError(500, "u")], 2: [page("followers", ("2026-10-20T10:00:00", 2))]})
    state = {}
    stats = run(tmp_path, client, [job(1), job(2)], state)
    assert stats["errors"] == 1 and state[("followers", 2)]["status"] == "ok"
    failed = state[("followers", 1)]
    assert (failed["status"], failed["tries"], failed["last_pulled"], failed["last_observed_at"]) == ("error", "1", "", "")
    # due again the next day, as a backfill game and as an upcoming game
    tomorrow = date(2026, 10, 21)
    assert [(j.kind, j.appid) for j in cg.plan([], [launched(1, "2025-06-01")], state, tomorrow, POLICY)
            if j.kind == "followers"] == [("followers", 1)]
    assert [j.appid for j in cg.plan([upcoming(1)], [], state, tomorrow, POLICY)] == [1]


def test_incremental_pull_passes_since_and_keeps_the_old_observation_time(tmp_path):
    since = datetime(2026, 10, 19, 10, tzinfo=timezone.utc)
    client = FakeGP({1: [page("followers", ("2026-10-20T10:00:00", 12), ("2026-10-19T10:00:00", 11))]})
    state = pulled(1, "followers", "2026-10-19T19:00:00+00:00", observed="2026-10-19T10:00:00+00:00")
    run(tmp_path, client, [job(1, since=since)], state)
    assert [r["followers"] for r in read_points(tmp_path, "followers")] == ["12"]
    assert state[("followers", 1)]["points"] == "6"


def test_no_new_points_keeps_status_ok_but_stale_if_old(tmp_path):
    since = datetime(2026, 8, 1, tzinfo=timezone.utc)
    client = FakeGP({1: [page("followers", ("2026-08-01T00:00:00", 3))]})
    state = pulled(1, "followers", "2026-08-02T00:00:00+00:00", observed="2026-08-01T00:00:00+00:00")
    run(tmp_path, client, [job(1, since=since)], state)
    assert state[("followers", 1)]["status"] == "stale"


def test_each_save_writes_its_own_part_file(tmp_path):
    client = FakeGP({i: [page("followers", ("2026-10-20T10:00:00", i))] for i in (1, 2, 3)})
    run(tmp_path, client, [job(1), job(2), job(3)], {}, checkpoint=2)
    assert sorted(p.name for p in (tmp_path / "followers").glob("*.csv.gz")) == [
        "2026-10-20T190000-001.csv.gz", "2026-10-20T190000-002.csv.gz"]
    assert [r["appid"] for r in read_points(tmp_path, "followers")] == ["1", "2", "3"]


def test_a_later_run_the_same_day_keeps_the_earlier_files(tmp_path):
    run(tmp_path, FakeGP({1: [page("followers", ("2026-10-20T10:00:00", 1))]}), [job(1)], {})
    later = NOW + timedelta(hours=4)
    cg.run([job(2)], FakeGP({2: [page("followers", ("2026-10-20T10:00:00", 2))]}), "KEY", {}, tmp_path, later, 900)
    assert [r["appid"] for r in read_points(tmp_path, "followers")] == ["1", "2"]


def test_a_run_never_overwrites_a_file_of_the_same_name(tmp_path):
    for appid in (1, 2):
        run(tmp_path, FakeGP({appid: [page("followers", ("2026-10-20T10:00:00", appid))]}), [job(appid)], {})
    assert [r["appid"] for r in read_points(tmp_path, "followers")] == ["1", "2"]


def test_run_stops_between_jobs_when_time_is_up(tmp_path):
    client = FakeGP({i: [page("followers", ("2026-10-20T10:00:00", i))] for i in (1, 2)})
    stats = run(tmp_path, client, [job(1), job(2)], {}, max_minutes=60, clock=lambda: client.requests_made * 3600)
    assert stats["stopped"] == "time" and client.requests_made == 1
    assert [r["appid"] for r in read_points(tmp_path, "followers")] == ["1"]


def test_a_day_whose_only_429_came_on_the_first_request_may_run_again(tmp_path):
    storage.write_csv(tmp_path / "runs.csv", [{"date": "2026-10-20", "started_at": "2026-10-20T02:00:00+00:00",
                      "requests": 3, "jobs": 0, "stopped": "rate_limited"}], cg.RUN_FIELDS)
    client = FakeGP({1: [page("followers", ("2026-10-20T10:00:00", 1))]})
    assert run(tmp_path, client, [job(1)], {}, budget=95)["stopped"] == "done"


def test_main_settings_come_from_env_and_flags(tmp_path, monkeypatch):
    monkeypatch.setenv("GP_API_KEY", "KEY")
    monkeypatch.delenv("GP_DAILY_BUDGET", raising=False)
    monkeypatch.setenv("GP_INTERVAL", "0.4")
    seen, clients = {}, []
    monkeypatch.setattr(cg, "Client", lambda **kw: clients.append(kw) or object())
    monkeypatch.setattr(cg, "run", lambda todo, client, key, state, gp_dir, now, budget, **k:
                        seen.update(k, budget=budget) or {"stopped": "time"})
    data = tmp_path / "data"
    storage.write_csv(data / "upcoming" / "snapshots" / "2026-10-20.csv.gz", [upcoming(1)],
                      ["appid", "precision", "date_end", "wishlist_rank"])
    args = ["--data-dir", str(data), "--gp-dir", str(tmp_path / "gp"), "--today", "2026-10-20"]
    assert cg.main(args) == 0   # a stop on time is not a failure
    assert seen["budget"] == 95 and seen["max_minutes"] is None and seen["checkpoint"] == 100
    assert clients[-1]["host_intervals"] == {cg.gp.HOST: 0.4}
    cg.main(args + ["--max-minutes", "55", "--checkpoint", "20", "--budget", "7", "--gp-interval", "0.5"])
    assert (seen["budget"], seen["max_minutes"], seen["checkpoint"]) == (7, 55, 20)
    assert clients[-1]["host_intervals"] == {cg.gp.HOST: 0.5}


def test_players_go_to_their_own_file(tmp_path):
    client = FakeGP({1: [page("players", ("2026-10-20T10:00:00", 40))]})
    run(tmp_path, client, [job(1, kind="players")], {})
    assert read_points(tmp_path, "players")[0]["players"] == "40"


def test_load_state_round_trip(tmp_path):
    state = pulled(1, "followers", "2026-10-20T19:00:00+00:00")
    cg.save_state(tmp_path, state)
    assert cg.load_state(tmp_path) == {k: {f: v.get(f, "") for f in cg.STATE_FIELDS} for k, v in state.items()}


def test_state_written_before_the_retry_columns_still_loads_and_plans(tmp_path):
    (tmp_path / "state.csv").write_text(
        "appid,kind,last_pulled,status,last_observed_at,points\n"
        "1,followers,2026-10-12T19:00:00+00:00,null,,0\n"
        "2,followers,2026-10-12T19:00:00+00:00,ok,2026-10-19T10:00:00+00:00,30\n")
    state = cg.load_state(tmp_path)
    assert cg._tries(state[("followers", 1)]) == 1 and cg._tries(state[("followers", 2)]) == 0
    got = cg.plan([], [launched(1, "2026-10-04"), launched(2, "2026-10-04")], state, TODAY, POLICY)
    assert [(j.priority, j.appid) for j in got] == [(1, 1)]  # 2 already has its launch week
    cg.save_state(tmp_path, state)
    assert list(storage.read_csv(tmp_path / "state.csv")[0]) == cg.STATE_FIELDS


def test_main_dry_run_needs_no_key(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GP_API_KEY", raising=False)
    data = tmp_path / "data"
    storage.write_csv(data / "upcoming" / "snapshots" / "2026-10-20.csv.gz", [upcoming(1)],
                      ["appid", "precision", "date_end", "wishlist_rank"])
    assert cg.main(["--data-dir", str(data), "--gp-dir", str(tmp_path / "gp"), "--today", "2026-10-20",
                    "--dry-run"]) == 0


def test_main_without_key_fails_loudly(tmp_path, monkeypatch):
    monkeypatch.delenv("GP_API_KEY", raising=False)
    data = tmp_path / "data"
    storage.write_csv(data / "upcoming" / "snapshots" / "2026-10-20.csv.gz", [upcoming(1)],
                      ["appid", "precision", "date_end", "wishlist_rank"])
    with pytest.raises(SystemExit, match="GP_API_KEY"):
        cg.main(["--data-dir", str(data), "--gp-dir", str(tmp_path / "gp"), "--today", "2026-10-20"])


def test_a_players_pull_starts_at_its_seek_point(tmp_path):
    client = FakeGP({1: [page("players", ("2026-10-18T10:00:00", 40))]})
    todo = [j for j in cg.plan([], [launched(1, "2026-09-18")], {}, TODAY, POLICY) if j.kind == "players"]
    run(tmp_path, client, todo, {})
    assert client.calls[0][1]["cursor"] == "2026-10-19T00:00:00Z"


def test_a_seek_that_ends_long_ago_is_not_stale(tmp_path):
    # stale means GP stopped updating; a players seek ends at launch + 31 days by design
    todo = [j for j in cg.plan([], [launched(1, "2025-01-10")], {}, TODAY, POLICY) if j.kind == "players"]
    reply = page("players", ("2025-02-09T23:00:00", 40), ("2025-01-10T00:00:00", 7))
    state = {}
    run(tmp_path, FakeGP({1: [reply]}), todo, state)
    assert state[("players", 1)]["status"] == "ok"


def test_main_refuses_a_refresh_date_after_the_run_day(tmp_path, monkeypatch):
    monkeypatch.delenv("GP_API_KEY", raising=False)
    data = tmp_path / "data"
    storage.write_csv(data / "upcoming" / "snapshots" / "2026-10-20.csv.gz", [upcoming(1)],
                      ["appid", "precision", "date_end", "wishlist_rank"])
    args = ["--data-dir", str(data), "--gp-dir", str(tmp_path / "gp"), "--today", "2026-10-20", "--dry-run"]
    with pytest.raises(SystemExit, match="refresh-before"):
        cg.main(args + ["--refresh-before", "2026-10-21"])
    assert cg.main(args + ["--refresh-before", "2026-10-20"]) == 0


def test_main_puts_players_after_every_followers_job_when_their_share_is_0(tmp_path, monkeypatch):
    monkeypatch.delenv("GP_API_KEY", raising=False)
    monkeypatch.setenv("GP_PLAYERS_SHARE", "0")
    data = tmp_path / "data"
    storage.write_csv(data / "upcoming" / "snapshots" / "2026-10-20.csv.gz", [upcoming(9)],
                      ["appid", "precision", "date_end", "wishlist_rank"])
    storage.write_csv(data / "history" / "games.csv", [launched(i, "2026-09-01") for i in (1, 2)],
                      list(launched(1, "2026-09-01")))
    orders = []
    real = cg.interleave

    def spy(todo, players_slots):
        ordered = real(todo, players_slots)
        orders.append([(j.priority, j.kind) for j in ordered])
        return ordered

    monkeypatch.setattr(cg, "interleave", spy)
    args = ["--data-dir", str(data), "--gp-dir", str(tmp_path / "gp"), "--today", "2026-10-20", "--dry-run"]
    players_last = [(1, "followers"), (1, "followers"), (2, "followers"), (0, "players"), (0, "players")]
    assert cg.main(args + ["--budget", "100"]) == 0
    assert orders[-1] == players_last
    cg.main(args + ["--budget", "4", "--players-share", "0.5"])    # the flag wins over the env: 2 slots
    assert orders[-1][:2] == [(0, "players")] * 2
    cg.main(args + ["--budget", "3", "--players-share", "0.25"])   # a share that rounds to 0 slots
    assert orders[-1] == players_last
    storage.write_csv(tmp_path / "gp" / "runs.csv", [{"date": "2026-10-20", "started_at": "x", "requests": 101}],
                      cg.RUN_FIELDS)
    cg.main(args + ["--budget", "100", "--players-share", "1"])    # no budget left
    assert orders[-1] == players_last


def test_run_stops_when_429s_persist_after_the_clients_retries(tmp_path):
    client = FakeGP({1: [HTTPStatusError(429, "u")], 2: [page("followers")]})
    stats = run(tmp_path, client, [job(1), job(2)], {})
    assert stats["stopped"] == "rate_limited" and client.requests_made == 1


def test_a_pull_cut_short_by_the_budget_is_kept_and_resumed(tmp_path):
    storage.write_csv(tmp_path / "runs.csv", [{"date": "2026-10-20", "started_at": "x", "requests": 899}],
                      cg.RUN_FIELDS)
    first = page("followers", ("2026-10-20T10:00:00", 9), cursor="2026-10-19T00:00:00")
    client = FakeGP({1: [first]})
    state = {}
    run(tmp_path, client, [job(1)], state, budget=900)
    row = state[("followers", 1)]
    assert (row["status"], row["resume_cursor"], row["resume_since"]) == ("partial", "2026-10-19T00:00:00", "")
    assert len(read_points(tmp_path, "followers")) == 1
    # the next day it goes on from the cursor, not from the newest point
    nxt = [j for j in cg.plan([], [launched(1, "2025-06-01")], state, date(2026, 10, 21), POLICY)
           if j.kind == "followers"]
    assert [(j.priority, j.appid, j.cursor, j.since) for j in nxt] == [(0, 1, "2026-10-19T00:00:00", None)]


# -- missing data is retried, within limits -------------------------------------

def _plan(state, *, history=(), snapshot=(), today=TODAY, kind=None):
    return [(j.priority, j.kind, j.appid) for j in cg.plan(list(snapshot), list(history), state, today, POLICY)
            if kind in (None, j.kind)]


def test_post_launch_followers_missing_then_available_is_retried_and_recovered(tmp_path):
    hist = [launched(1, "2026-10-12")]
    state = {}
    day8 = datetime(2026, 10, 20, 19, tzinfo=timezone.utc)
    cg.run(cg.plan([], hist, state, day8.date(), POLICY), FakeGP({1: [HTTPStatusError(404, "u")]}), "KEY",
           state, tmp_path, day8, 900)
    assert state[("followers", 1)]["status"] == "not_in_dataset"
    assert _plan(state, history=hist, today=date(2026, 10, 21)) == [(1, "followers", 1)]  # 1 day later
    day9 = datetime(2026, 10, 21, 19, tzinfo=timezone.utc)
    cg.run(cg.plan([], hist, state, day9.date(), POLICY), FakeGP({1: [page("followers")]}), "KEY",
           state, tmp_path, day9, 900)
    assert (state[("followers", 1)]["status"], state[("followers", 1)]["tries"]) == ("null", "2")
    assert _plan(state, history=hist, today=date(2026, 10, 22)) == []                    # waits 2 days
    assert _plan(state, history=hist, today=date(2026, 10, 23)) == [(1, "followers", 1)]
    day11 = datetime(2026, 10, 23, 19, tzinfo=timezone.utc)
    reply = page("followers", ("2026-10-23T08:00:00", 120), ("2026-10-11T08:00:00", 40))
    cg.run(cg.plan([], hist, state, day11.date(), POLICY), FakeGP({1: [reply]}), "KEY", state, tmp_path, day11, 900)
    row = state[("followers", 1)]
    assert (row["status"], row["tries"], row["points"]) == ("ok", "0", "2")
    assert _plan(state, history=hist, today=date(2026, 10, 24)) == []  # launch week is in: done


def test_post_launch_retries_give_up_after_max_tries():
    hist = [launched(1, "2026-10-01")]
    row = {"appid": "1", "kind": "followers", "last_pulled": "2026-10-12T19:00:00+00:00",
           "last_tried": "2026-10-12T19:00:00+00:00", "status": "null", "last_observed_at": "", "points": "0",
           "tries": "4"}
    assert _plan({("followers", 1): row}, history=hist) == [(1, "followers", 1)]   # 8 days after try 4
    assert _plan({("followers", 1): {**row, "tries": "5"}}, history=hist) == []    # confirmed unavailable


def test_launch_week_that_gp_has_not_reached_yet_is_pulled_again():
    hist = [launched(1, "2026-10-10")]
    row = {"appid": "1", "kind": "followers", "last_pulled": "2026-10-18T19:00:00+00:00",
           "last_tried": "2026-10-18T19:00:00+00:00", "status": "ok",
           "last_observed_at": "2026-10-13T08:00:00+00:00", "points": "200", "tries": "0"}
    assert _plan({("followers", 1): row}, history=hist) == [(1, "followers", 1)]
    seen = {**row, "last_observed_at": "2026-10-16T08:00:00+00:00"}
    assert _plan({("followers", 1): seen}, history=hist) == []


def test_players_with_no_data_are_retried_inside_the_post_launch_window():
    row = {"appid": "1", "kind": "players", "last_pulled": "2026-10-10T19:00:00+00:00",
           "last_tried": "2026-10-10T19:00:00+00:00", "status": "null", "last_observed_at": "", "points": "0",
           "tries": "1"}
    assert (0, "players", 1) in _plan({("players", 1): row}, history=[launched(1, "2026-09-05")])     # day 45
    assert (0, "players", 1) in _plan({("players", 1): row}, history=[launched(1, "2026-08-21")])     # day 60
    assert (0, "players", 1) not in _plan({("players", 1): row}, history=[launched(1, "2026-08-20")])  # day 61
    got = {**row, "status": "ok", "tries": "0", "points": "900"}
    assert (0, "players", 1) not in _plan({("players", 1): got}, history=[launched(1, "2026-09-05")])


def test_backfill_retries_failed_requests_but_not_confirmed_missing_data():
    hist = [launched(1, "2025-06-01")]
    error = {"appid": "1", "kind": "followers", "last_pulled": "", "last_tried": "2026-10-19T19:00:00+00:00",
             "status": "error", "last_observed_at": "", "points": "0", "tries": "1"}
    assert _plan({("followers", 1): error}, history=hist, kind="followers") == [(3, "followers", 1)]
    assert _plan({("followers", 1): {**error, "tries": "2"}}, history=hist, kind="followers") == []  # waits 2 days
    missing = {**error, "status": "not_in_dataset", "last_pulled": "2026-10-01T19:00:00+00:00"}
    assert _plan({("followers", 1): missing}, history=hist, kind="followers") == []


def test_a_failed_refresh_keeps_earlier_data(tmp_path):
    state = pulled(1, "followers", "2026-08-01T19:00:00+00:00", observed="2026-08-01T08:00:00+00:00")
    run(tmp_path, FakeGP({1: [HTTPStatusError(503, "u")]}), [job(1)], state)
    row = state[("followers", 1)]
    assert (row["status"], row["last_pulled"], row["last_observed_at"], row["points"]) == (
        "error", "2026-08-01T19:00:00+00:00", "2026-08-01T08:00:00+00:00", "5")


def test_zero_is_kept_as_a_value_and_missing_values_are_not_zero(tmp_path):
    reply = {"history": [{"players": 0, "added": "2026-10-20T10:00:00"},
                         {"players": None, "added": "2026-10-20T09:00:00"},
                         {"players": 3, "added": "2026-10-20T08:00:00"}], "nextCursor": None}
    run(tmp_path, FakeGP({1: [reply]}), [job(1, kind="players")], {})
    rows = sorted(read_points(tmp_path, "players"), key=lambda r: r["observed_at"])
    assert [(r["observed_at"][11:13], r["players"]) for r in rows] == [("08", "3"), ("10", "0")]


def test_a_day_that_ended_rate_limited_does_not_start_again(tmp_path):
    storage.write_csv(tmp_path / "runs.csv", [{"date": "2026-10-20", "started_at": "x", "requests": 3,
                                               "jobs": 2, "stopped": "rate_limited"}], cg.RUN_FIELDS)
    client = FakeGP({1: [page("followers", ("2026-10-20T10:00:00", 1))]})
    stats = run(tmp_path, client, [job(1)])
    assert client.requests_made == 0 and stats["stopped"] == "budget"


def _rate_limited_row(started: datetime, jobs=5) -> dict:
    return {"date": "2026-10-20", "started_at": started.isoformat(), "requests": 5,
            "jobs": jobs, "stopped": "rate_limited"}


def test_a_429_more_than_3_hours_ago_does_not_block_a_run(tmp_path):
    storage.write_csv(tmp_path / "runs.csv", [_rate_limited_row(NOW - timedelta(hours=4))], cg.RUN_FIELDS)
    client = FakeGP({1: [page("followers", ("2026-10-20T10:00:00", 1))]})
    stats = run(tmp_path, client, [job(1)], budget=95)
    assert client.requests_made == 1 and stats["stopped"] == "done"
    assert cg.used_today(tmp_path, "2026-10-20") == 6  # allowed was budget - used (5)


def test_a_429_less_than_3_hours_ago_blocks_a_run(tmp_path):
    storage.write_csv(tmp_path / "runs.csv", [_rate_limited_row(NOW - timedelta(hours=1))], cg.RUN_FIELDS)
    client = FakeGP({1: [page("followers", ("2026-10-20T10:00:00", 1))]})
    run(tmp_path, client, [job(1)], budget=95)
    assert client.requests_made == 0


def test_a_first_request_429_never_blocks_even_when_recent(tmp_path):
    storage.write_csv(tmp_path / "runs.csv", [_rate_limited_row(NOW - timedelta(minutes=5), jobs=0)], cg.RUN_FIELDS)
    assert not cg.rate_limited_recently(tmp_path, NOW, 3)


def test_the_wait_comes_from_the_policy(tmp_path):
    storage.write_csv(tmp_path / "runs.csv", [_rate_limited_row(NOW - timedelta(hours=4))], cg.RUN_FIELDS)
    client = FakeGP({1: [page("followers", ("2026-10-20T10:00:00", 1))]})
    run(tmp_path, client, [job(1)], budget=95, policy=cg.Policy(rate_limit_wait_hours=6))
    assert client.requests_made == 0


def test_a_429_is_not_counted_against_the_game(tmp_path):
    state = {}
    run(tmp_path, FakeGP({1: [HTTPStatusError(429, "u")]}), [job(1)], state)
    assert state == {}


# -- histories longer than the page cap ---------------------------------------

class PagedGP:
    """Fake Games Popularity history for one game: `n` daily points, `per_page` per page,
    newest first. The cursor is the time of the next page's first point, and that point
    is repeated at the end of the page before (to check that overlaps give no duplicates)."""

    def __init__(self, n, per_page, newest="2026-10-20T08:00:00", fail_at=None):
        end = datetime.fromisoformat(newest)
        self.times = [(end - timedelta(days=i)).isoformat() for i in range(n)]
        self.per_page, self.fail_at = per_page, fail_at
        self.requests_made = 0

    def get_json(self, url, params=None):
        self.requests_made += 1
        if self.fail_at is not None and self.requests_made == self.fail_at:
            raise HTTPStatusError(503, "u")
        start = self.times.index(params["cursor"]) if "cursor" in params else 0
        chunk = self.times[start:start + self.per_page + 1]  # one extra: the overlap
        nxt = self.times[start + self.per_page] if start + self.per_page < len(self.times) else None
        return {"history": [{"followers": 10000 - self.times.index(t), "added": t} for t in chunk],
                "nextCursor": nxt}


def _followers_plan(snapshot, hist, state, today, policy=POLICY):
    return [j for j in cg.plan(snapshot, hist, state, today, policy) if j.kind == "followers"]  # PagedGP has no players


def _collect_days(tmp_path, client, days, hist):
    state = {}
    for d in range(days):
        now = datetime(2026, 10, 20 + d, 19, tzinfo=timezone.utc)
        cg.run(_followers_plan([], hist, state, now.date()), client, "KEY", state, tmp_path, now, 900)
    return state


def test_history_longer_than_five_pages_is_completed_over_several_runs(tmp_path):
    client = PagedGP(n=23, per_page=2)  # 12 pages
    state = _collect_days(tmp_path, client, 4, [launched(1, "2025-06-01")])
    rows = read_points(tmp_path, "followers")
    times = sorted(r["observed_at"][:19] for r in rows)
    assert times == sorted(client.times) and len(set(times)) == len(times)  # all of them, once each
    row = state[("followers", 1)]
    assert (row["status"], row["resume_cursor"], row["points"]) == ("ok", "", "23")
    assert row["last_observed_at"].startswith("2026-10-20T08:00:00")
    assert client.requests_made == 12


def test_interrupted_pagination_resumes_without_gaps_or_duplicates(tmp_path):
    client = PagedGP(n=15, per_page=2, fail_at=7)  # page 2 of the resume fails
    state = _collect_days(tmp_path, client, 5, [launched(1, "2025-06-01")])
    rows = read_points(tmp_path, "followers")
    times = sorted(r["observed_at"][:19] for r in rows)
    assert times == sorted(client.times) and len(set(times)) == len(times)
    assert state[("followers", 1)]["resume_cursor"] == "" and state[("followers", 1)]["points"] == "15"


def test_a_refresh_after_a_partial_pull_does_not_skip_the_gap(tmp_path):
    client = PagedGP(n=12, per_page=2)
    hist = [launched(1, "2025-06-01")]
    state = {}
    now = datetime(2026, 10, 20, 19, tzinfo=timezone.utc)
    cg.run(_followers_plan([], hist, state, now.date()), client, "KEY", state, tmp_path, now, 900)
    assert state[("followers", 1)]["status"] == "partial"
    # an upcoming-game refresh is held back until the older pages are in
    assert [(j.priority, j.cursor is not None)
            for j in _followers_plan([upcoming(1)], hist, state, date(2026, 10, 21))] == [(0, True)]
    # and so is a --refresh-before one, also on a day the resume waits
    assert _followers_plan([upcoming(1)], hist, state, now.date(), cg.Policy(refresh_before=date(2026, 10, 22))) == []


def test_a_killed_run_has_already_counted_its_requests(tmp_path):
    seen = {}

    class Killed(FakeGP):
        def get_json(self, url, params=None):
            if self.requests_made == 3:  # what a run killed now would leave behind
                seen["runs"] = storage.read_csv(tmp_path / "runs.csv")
            return super().get_json(url, params)

    client = Killed({i: [page("followers", ("2026-10-20T10:00:00", i))] for i in range(1, 5)})
    cg.run([job(i) for i in range(1, 5)], client, "KEY", {}, tmp_path, NOW, 900, checkpoint=2)
    assert [(r["requests"], r["stopped"]) for r in seen["runs"]] == [("2", "running")]
    assert cg.used_today(tmp_path, "2026-10-20") == 4  # the finished run replaced its own row
    assert storage.read_csv(tmp_path / "runs.csv")[0]["stopped"] == "done"



def test_hitting_the_ceiling_mid_pull_keeps_its_pages_and_resumes_tomorrow(tmp_path):
    first = page("players", ("2026-10-20T10:00:00", 50), cursor="2026-09-01T00:00:00")
    client = FakeGP({1: [first, HTTPStatusError(429, "u")], 2: [page("players", ("2026-10-20T10:00:00", 9))]})
    state = {}
    stats = run(tmp_path, client, [job(1, kind="players"), job(2, kind="players")], state)
    assert stats["stopped"] == "rate_limited" and set(state) == {("players", 1)}  # game 2 not tried
    assert state[("players", 1)]["resume_cursor"] == "2026-09-01T00:00:00"
    assert read_points(tmp_path, "players")[0]["players"] == "50"
    assert storage.read_csv(tmp_path / "runs.csv")[0]["stopped"] == "rate_limited"
    assert cg.rate_limited_recently(tmp_path, NOW, 3)


def test_main_exits_0_when_the_daily_ceiling_stops_the_run(tmp_path, monkeypatch):
    monkeypatch.setenv("GP_API_KEY", "KEY")
    monkeypatch.setattr(cg, "run", lambda *a, **k: {"stopped": "rate_limited", "requests": 270})
    data = tmp_path / "data"
    storage.write_csv(data / "upcoming" / "snapshots" / "2026-10-20.csv.gz", [upcoming(1)],
                      ["appid", "precision", "date_end", "wishlist_rank"])
    args = ["--data-dir", str(data), "--gp-dir", str(tmp_path / "gp"), "--today", "2026-10-20"]
    assert cg.main(args) == 0
    monkeypatch.setattr(cg, "run", lambda *a, **k: {"stopped": "errors", "requests": 10})
    assert cg.main(args) == 1
    seen = {}
    monkeypatch.setattr(cg, "run", lambda *a, **k: seen.update(k) or {"stopped": "done"})
    cg.main(args)
    assert seen["build_latest_file"] is False
    cg.main(args + ["--build-latest"])
    assert seen["build_latest_file"] is True


# -- latest followers ------------------------------------------------------------

def latest(path):
    return [(r["appid"], r["followers"], r["observed_at"]) for r in storage.read_csv(path / cg.LATEST_FILE)]


FOLLOWER_FIELDS = ["appid", "followers", "observed_at", "fetched_at"]


def test_latest_followers_keeps_the_newest_point_per_game(tmp_path):
    client = FakeGP({1: [page("followers", ("2026-10-20T10:00:00", 12), ("2026-10-19T10:00:00", 11))],
                     2: [page("players", ("2026-10-20T10:00:00", 5))]})
    run(tmp_path, client, [job(1), job(2, kind="players")], build_latest_file=True)  # a new dataset: no day files
    assert latest(tmp_path) == [("1", "12", "2026-10-20T10:00:00+00:00")]  # players are not followers
    # a later run with an older point (a resumed long history) does not replace it
    client = FakeGP({1: [page("followers", ("2026-01-01T00:00:00", 3))],
                     3: [page("followers", ("2026-10-18T00:00:00", 0))]})
    run(tmp_path, client, [job(1), job(3)])
    assert latest(tmp_path) == [("1", "12", "2026-10-20T10:00:00+00:00"), ("3", "0", "2026-10-18T00:00:00+00:00")]


def test_latest_followers_is_built_from_the_day_files_when_missing(tmp_path):
    storage.write_csv(tmp_path / "followers" / "2026-10-12.csv.gz", [
        {"appid": 1, "followers": 50, "observed_at": "2026-10-11T00:00:00+00:00"},
        {"appid": 2, "followers": 7, "observed_at": "2026-10-11T00:00:00+00:00"},
        {"appid": 2, "followers": "", "observed_at": "2026-10-12T00:00:00+00:00"}],  # missing, not a value
        FOLLOWER_FIELDS)
    storage.write_csv(tmp_path / "followers" / "2026-10-13.csv.gz", [
        {"appid": 1, "followers": 40, "observed_at": "2026-09-01T00:00:00+00:00"},  # older point, later file
        {"appid": 2, "followers": 9, "observed_at": "2026-10-12T12:00:00+00:00"}], FOLLOWER_FIELDS)
    run(tmp_path, FakeGP({}), [], budget=0, build_latest_file=True)  # a run with nothing to do still builds it
    assert latest(tmp_path) == [("1", "50", "2026-10-11T00:00:00+00:00"), ("2", "9", "2026-10-12T12:00:00+00:00")]
    # once it exists, the day files are not read again
    (tmp_path / "followers" / "2026-10-12.csv.gz").unlink()
    run(tmp_path, FakeGP({3: [page("followers", ("2026-10-20T10:00:00", 1))]}), [job(3)], build_latest_file=True)
    assert [a for a, _, _ in latest(tmp_path)] == ["1", "2", "3"]


def test_latest_followers_is_not_started_without_the_flag(tmp_path, caplog):
    # a local run with only some day files must not start a file that would stay wrong
    storage.write_csv(tmp_path / "followers" / "2026-10-12.csv.gz", [
        {"appid": 1, "followers": 50, "observed_at": "2026-10-11T00:00:00+00:00"}], FOLLOWER_FIELDS)
    run(tmp_path, FakeGP({3: [page("followers", ("2026-10-20T10:00:00", 1))]}), [job(3)])
    assert not (tmp_path / cg.LATEST_FILE).exists()
    assert cg.LATEST_FILE in caplog.text
    assert list((tmp_path / "followers").glob(f"{NOW.date()}T*.csv.gz"))  # the points themselves are saved


def test_latest_followers_breaks_ties_like_the_site_scan(tmp_path):
    from analysis import site_data

    same = "2026-10-11T00:00:00+00:00"
    storage.write_csv(tmp_path / "followers" / "2026-10-12.csv.gz",
                      [{"appid": 1, "followers": 50, "observed_at": same}], FOLLOWER_FIELDS)
    storage.write_csv(tmp_path / "followers" / "2026-10-13.csv.gz",
                      [{"appid": 1, "followers": 52, "observed_at": same}], FOLLOWER_FIELDS)  # fetched again
    scanned = site_data.newest_followers(tmp_path)
    cg.build_latest(tmp_path)
    assert latest(tmp_path) == [("1", "52", same)]
    assert scanned == site_data.newest_followers(tmp_path) == {1: 52}   # the later fetch wins in both
    # a run fetching the same point again replaces it too
    cg.update_latest(tmp_path, [{"appid": 1, "followers": 53, "observed_at": same}])
    assert latest(tmp_path) == [("1", "53", same)]
