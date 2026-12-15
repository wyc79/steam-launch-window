"""Follower and player history from Games Popularity, within a daily request budget.

One request returns a game's whole daily follower series, so how often a game
is pulled only decides how fresh its newest value is. Jobs, most urgent first:
  0. players, once, for every game launched since 2024-03-15 and at least 32 days ago:
     the pull starts at day 31 and goes back to the day before launch (hourly counts
     for the first month, one page, so one request at any age); oldest launch first
  1. followers, about 8 days after launch (whole pre-launch series plus launch week);
     missed ones are caught up for 60 days, then by the backfill; paid launches
     first (free ones and early access exits after), then oldest launch first
  2. followers for every upcoming game with a date or a wishlist rank, every 60 days
  3. backfill: followers for games launched since 2024-03-15 (and more than 60 days
     ago; newer ones get job 1) that were never pulled;
     paid launches with 10+ reviews first, then 1+, then the rest; newest first
  4. refresh, only with --refresh-before: followers once more for games launched since
     2024-03-15 (8+ days ago) last pulled before that date, in the backfill's order;
     upcoming games pulled before it are due in job 2 whatever their 60-day clock says

Before all of these, a pull that stopped at the page cap (or the budget) is resumed
from where it stopped, so a long history is fetched over several runs without gaps.

Budget share: players get the first --players-share (GP_PLAYERS_SHARE, default 0.25)
of the requests left today, then every followers job runs (jobs 1 to 4), then the
other players. With a share of 0, every followers job runs before any players job.

Retries: a pull that brought no new points (a failed request, no data, 404, or
nothing newer) is retried after 1, 2, 4, 8... days (at most 32): within 60 days of
launch for jobs 0 and 1, failed requests only after that and for job 3, and failed
requests early for job 2 (the rest wait for its 60-day refresh). A --refresh-before
pull waits the same way after a failure. After 5 such pulls in a row a game is left
alone by jobs 0, 1 and 3 (job 4 still pulls it once).

The run stops when the day's budget is used (requests already made today, from
runs.csv, count too), at the first 429 that outlasts the retries (the daily ceiling;
a pull it cuts short keeps its pages and is resumed; exit code 0), or after too many
errors in a row. A run does not start when a run on the same UTC day ended with a 429 after at least one job
and began less than 3 hours earlier (Policy.rate_limit_wait_hours; the free quota looks like a
rolling 24 hours, so the block is short). A 429 on the first request never blocks a later run. --max-minutes stops the run between
jobs (never mid-pull) once it has lasted that long; the run ends as "time", exit code 0.
--budget defaults to GP_DAILY_BUDGET or 95, --gp-interval to GP_INTERVAL or 1.2 seconds.

Reads (under --data-dir): the newest upcoming snapshot and history/games.csv.
Writes (under --gp-dir; the daily job syncs it with gp/ in the public Hugging Face dataset):
  followers/YYYY-MM-DDTHHMMSS-NNN.csv.gz  the points fetched since the last save: appid,
                               followers, observed_at, fetched_at. The name is the run's start
                               time (UTC) and a per-run counter from 001, so no save reads or
                               rewrites an earlier file and runs never share a name. Old
                               YYYY-MM-DD.csv.gz files stay; readers glob *.csv.gz and drop repeats
  players/...                  same, with players
  latest_followers.csv         the newest follower point per game (by observed_at): appid,
                               followers, observed_at; updated with each run's points. When it
                               is missing, --build-latest builds it from every followers/*.csv.gz
                               (all of them must be in --gp-dir); without the flag it is not kept
  state.csv                    per (appid, kind): see below
  runs.csv                     one row per run: requests, results, why it stopped
state.csv columns: last_pulled (last answer from the API), last_tried (last attempt,
failed or not), status (of the last attempt), last_observed_at (newest point ever
fetched), points (fetched in total), tries (attempts in a row with no new points),
resume_cursor / resume_before / resume_since (where an unfinished pull goes on).
status is ok, null (no data), not_in_dataset (404), stale (newest point older than
14 days; never for a seek like the players pull, which ends at day 31), partial
(stopped at the page cap; the rest is fetched by a resume job) or error (the
request failed; earlier points and last_observed_at are kept).
Rows written before tries and last_tried existed count as 0 tries if ok, else 1.
observed_at is Games Popularity's own time for the point, fetched_at is ours.
"""

from __future__ import annotations

import collections
import logging
import os
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from . import gp, storage
from .common import base_parser, setup
from .collect_followers import latest_snapshot_path
from .http import Client, HTTPStatusError

STATE_FIELDS = ["appid", "kind", "last_pulled", "status", "last_observed_at", "points",
                "tries", "last_tried", "resume_cursor", "resume_before", "resume_since"]
RUN_FIELDS = ["date", "started_at", "requests", "jobs", "ok", "null", "not_in_dataset", "stale",
              "partial", "points", "errors", "stopped"]
LATEST_FIELDS = ["appid", "followers", "observed_at"]
LATEST_FILE = "latest_followers.csv"
MAX_PAGES = 5
time_monotonic = _time.monotonic

log = logging.getLogger("collect_gp")


@dataclass(frozen=True)
class Policy:
    post_launch_days: int = 8
    post_launch_window: int = 60
    players_days: int = 32         # players are due from this age
    players_until_days: int = 31   # and the pull starts here: one page of hourly points
    players_share: float = 0.25    # of the requests left today, for players before any followers job
    refresh_before: date | None = None  # followers pulled before this date are pulled once more
    refresh_days: int = 60
    stale_page_days: int = 30      # upcoming dates this far past are stale store pages, not tracked
    stale_days: int = 14
    backfill_since: date = date(2024, 3, 15)
    max_tries: int = 5           # pulls in a row with no new points before jobs 0, 1, 3 give up
    max_retry_wait: int = 32     # days
    rate_limit_wait_hours: float = 3  # a 429 after a finished job blocks runs for this long


@dataclass(frozen=True, order=True)
class Job:
    priority: int
    order: tuple
    kind: str = field(compare=False)
    appid: int = field(compare=False)
    since: datetime | None = field(default=None, compare=False)
    cursor: str | None = field(default=None, compare=False)        # resume an unfinished pull
    before: datetime | None = field(default=None, compare=False)
    until: datetime | None = field(default=None, compare=False)    # start the pull at this time


def _ts(raw: str | None) -> datetime | None:
    return datetime.fromisoformat(raw) if raw else None


def _tries(row: dict | None) -> int:
    if not row:
        return 0
    if row.get("tries") not in (None, ""):
        return int(row["tries"])
    return 0 if row.get("status") == "ok" else 1  # a row from before the column existed


def _last_tried(row: dict) -> datetime | None:
    return _ts(row.get("last_tried") or row.get("last_pulled"))


def retry_due(row: dict, today: date, policy: Policy) -> bool:
    """True once the wait after the last attempt is over: 1 day after a pull that got
    new points, else 1, 2, 4, 8... days (at most max_retry_wait) after the last of
    `tries` attempts that got none."""
    last = _last_tried(row)
    if last is None:
        return True
    wait = min(2 ** max(_tries(row) - 1, 0), policy.max_retry_wait)
    return (today - last.date()).days >= wait


def gave_up(row: dict | None, policy: Policy) -> bool:
    return _tries(row) >= policy.max_tries


def _midnight(d: date) -> datetime:
    return datetime.combine(d, time(0), tzinfo=timezone.utc)


def _paid(row: dict) -> bool:
    return row.get("is_free") == "0" and row.get("launch_type") != "ea_exit"


def _backfill_group(row: dict) -> int:
    reviews = int(row.get("reviews_total_now") or 0)
    paid = _paid(row)
    if paid and reviews >= 10:
        return 0
    if paid and reviews >= 1:
        return 1
    return 2


def plan(snapshot: list[dict], history: list[dict], state: dict, today: date, policy: Policy) -> list[Job]:
    """Due jobs, most urgent first, one per (kind, appid)."""
    best: dict[tuple[str, int], Job] = {}

    def add(job: Job):
        key = (job.kind, job.appid)
        if key not in best or job < best[key]:
            best[key] = job

    def retry(row):
        return retry_due(row, today, policy) and not gave_up(row, policy)

    def refresh_due(row):
        # pulled before --refresh-before; after a failure it waits like other retries
        # (a game the other jobs gave up on still gets this one)
        pulled_at = _ts(row.get("last_pulled"))
        return (policy.refresh_before is not None and (pulled_at is None or pulled_at.date() < policy.refresh_before)
                and retry_due(row, today, policy))

    # Unfinished pulls go on first; other jobs for that game wait until the gap is closed
    # (or the resume gives up, which leaves resume_cursor on record as a known gap).
    resuming = set()
    for (kind, appid), row in state.items():
        if row.get("resume_cursor") and not gave_up(row, policy):
            resuming.add((kind, appid))
            if retry_due(row, today, policy):
                add(Job(0, (0, appid), kind, appid, _ts(row.get("resume_since")),
                        row["resume_cursor"], _ts(row.get("resume_before"))))

    for row in history:
        appid = int(row["appid"])
        launch = date.fromisoformat(row["launch_date"])
        age = (today - launch).days
        followers = state.get(("followers", appid))
        players = state.get(("players", appid))
        since = _ts(followers["last_observed_at"]) if followers else None
        if ("followers", appid) not in resuming and policy.post_launch_days <= age <= policy.post_launch_window:
            # done once a point from the last day of the launch week is in
            seen_week = since is not None and since.date() >= launch + timedelta(days=6)
            tried = _last_tried(followers) if followers else None
            first_try = tried is None or tried.date() < launch + timedelta(days=policy.post_launch_days - 1)
            if not seen_week and (first_try or retry(followers)):
                add(Job(1, (0 if _paid(row) else 1, launch.toordinal(), appid), "followers", appid, since))
        # never pulled, or nothing came back last time (after day 60, only a failed request);
        # oldest launch first
        if (("players", appid) not in resuming and launch >= policy.backfill_since and age >= policy.players_days
                and (players is None or (_tries(players) > 0 and retry(players) and (
                    age <= policy.post_launch_window or players["status"] == "error")))):
            add(Job(0, (launch.toordinal(), appid), "players", appid, _midnight(launch - timedelta(days=1)),
                    until=_midnight(launch + timedelta(days=policy.players_until_days))))
        if (launch >= policy.backfill_since and age > policy.post_launch_window
                and ("followers", appid) not in resuming
                and (followers is None or (followers["status"] == "error" and retry(followers)))):
            add(Job(3, (_backfill_group(row), -launch.toordinal(), appid), "followers", appid, since))
        if (followers and launch >= policy.backfill_since and age >= policy.post_launch_days
                and ("followers", appid) not in resuming and refresh_due(followers)):
            add(Job(4, (_backfill_group(row), -launch.toordinal(), appid), "followers", appid, since))

    stale_before = (today - timedelta(days=policy.stale_page_days)).isoformat()
    for row in snapshot:
        dated = row.get("precision") not in ("", "unknown", None)
        if not (dated or row.get("wishlist_rank")):
            continue
        if dated and row["date_end"] < stale_before:
            continue
        appid = int(row["appid"])
        if ("followers", appid) in resuming:
            continue
        followers = state.get(("followers", appid))
        if followers:
            if followers["status"] == "error":
                if not retry_due(followers, today, policy):
                    continue
            elif ((today - _ts(followers["last_pulled"]).date()).days < policy.refresh_days
                  and not refresh_due(followers)):
                continue
        rank = int(row["wishlist_rank"]) if row.get("wishlist_rank") else 10**9
        order = (0 if followers is None else 1, row.get("date_end") or "9999", rank, appid)
        add(Job(2, order, "followers", appid, _ts(followers["last_observed_at"]) if followers else None))
    return sorted(best.values())


def interleave(jobs: list[Job], players_slots: int) -> list[Job]:
    """The run order for `plan`'s jobs: resumes, then the first `players_slots` players
    jobs, then every followers job (jobs 1 to 4, in plan order), then the other players."""
    resumes = [j for j in jobs if j.cursor]
    players = [j for j in jobs if j.kind == "players" and not j.cursor]
    followers = [j for j in jobs if j.kind == "followers" and not j.cursor]
    return resumes + players[:players_slots] + followers + players[players_slots:]


# -- state and output files ----------------------------------------------------

def load_state(gp_dir: Path) -> dict:
    return {(r["kind"], int(r["appid"])): r for r in storage.read_csv(gp_dir / "state.csv")}


def save_state(gp_dir: Path, state: dict) -> None:
    storage.write_csv(gp_dir / "state.csv", [state[k] for k in sorted(state)], STATE_FIELDS)


def _save_points(gp_dir: Path, prefix: str, counters: dict[str, int], points: dict[str, list[dict]]) -> None:
    """Write the points since the last save as a new part file, {kind}/{prefix}-{NNN}.csv.gz.
    `counters` holds the last number used per kind. An earlier file is never read or rewritten
    (a name already taken is skipped)."""
    for kind, rows in points.items():
        if not rows:
            continue
        while True:
            counters[kind] = counters.get(kind, 0) + 1
            path = gp_dir / kind / f"{prefix}-{counters[kind]:03d}.csv.gz"
            if not path.exists():
                break
        storage.write_csv(path, rows, ["appid", kind, "observed_at", "fetched_at"])
        if kind == "followers":
            update_latest(gp_dir, rows)
        rows.clear()


def _keep_newest(latest: dict[int, dict], rows) -> None:
    """Merge follower points into {appid: row}. A later point wins; on an equal observed_at
    the row merged last wins (a later fetch of the same point). analysis/site_data.py's
    scan of the day files uses the same rule."""
    for r in rows:
        if r["followers"] in (None, ""):
            continue
        appid = int(r["appid"])
        if appid not in latest or r["observed_at"] >= latest[appid]["observed_at"]:
            latest[appid] = {"appid": appid, "followers": r["followers"], "observed_at": r["observed_at"]}


def _write_latest(gp_dir: Path, latest: dict[int, dict]) -> None:
    storage.write_csv(gp_dir / LATEST_FILE, [latest[k] for k in sorted(latest)], LATEST_FIELDS)


def build_latest(gp_dir: Path) -> None:
    """latest_followers.csv from every followers/*.csv.gz, oldest day first. Only right
    when all of them are here: a file built from some would stay wrong."""
    latest: dict[int, dict] = {}
    for f in sorted((gp_dir / "followers").glob("*.csv.gz")):
        _keep_newest(latest, storage.read_csv(f))
    _write_latest(gp_dir, latest)


def update_latest(gp_dir: Path, rows) -> None:
    """Merge a run's follower points into latest_followers.csv, if it exists."""
    path = gp_dir / LATEST_FILE
    if not path.exists():
        return
    latest = {int(r["appid"]): r for r in storage.read_csv(path)}
    _keep_newest(latest, rows)
    _write_latest(gp_dir, latest)


def used_today(gp_dir: Path, day: str) -> int:
    return sum(int(r["requests"] or 0) for r in storage.read_csv(gp_dir / "runs.csv") if r["date"] == day)


def rate_limited_recently(gp_dir: Path, now: datetime, wait_hours: float) -> bool:
    """A run on this UTC day that got a 429 after at least one finished job and started less
    than wait_hours before now. A 429 on the first request says little about the day, so it
    does not block a later run. A start time that does not parse counts as blocking."""
    day = now.date().isoformat()
    for r in storage.read_csv(gp_dir / "runs.csv"):
        if r["date"] != day or r["stopped"] != "rate_limited" or int(r.get("jobs") or 0) <= 0:
            continue
        try:
            started = datetime.fromisoformat(r["started_at"])
        except ValueError:
            return True
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if now - started < timedelta(hours=wait_hours):
            return True
    return False


def pulled_row(job: Job, old: dict, res: gp.History, stamp: str, now: datetime, policy: Policy) -> dict:
    """The state row after a pull that got an answer. Earlier points and the newest
    observation time are kept whatever this pull brought."""
    newest = max([t for t, _ in res.points] + ([_ts(old["last_observed_at"])] if old.get("last_observed_at") else []),
                 default=None)
    status = res.status
    if status == "ok":
        if not res.complete:
            status = "partial"
        elif job.until is None and newest is not None and newest < now - timedelta(days=policy.stale_days):
            status = "stale"  # GP stopped updating; a seek ends in the past by design
    row = {
        "appid": str(job.appid), "kind": job.kind, "last_pulled": stamp, "last_tried": stamp, "status": status,
        "last_observed_at": newest.isoformat() if newest else "",
        "points": str(int(old.get("points") or 0) + len(res.points)),
        "tries": "0" if res.points else str(_tries(old) + 1),
        "resume_cursor": "", "resume_before": "", "resume_since": "",
    }
    if res.complete and not job.cursor and old.get("resume_cursor"):
        # a refresh while an unfinished pull is parked (it gave up): keep the gap on record
        row.update({f: old.get(f, "") for f in ("resume_cursor", "resume_before", "resume_since")})
    if not res.complete:
        # resume_since stays the target of the first unfinished pull; a resume never moves it
        target = old.get("resume_since", "") if job.cursor else (job.since.isoformat() if job.since else "")
        oldest = res.oldest or _ts(old.get("resume_before"))
        row.update(resume_cursor=res.next_cursor, resume_before=oldest.isoformat() if oldest else "",
                   resume_since=target)
    return row


def failed_row(job: Job, old: dict, stamp: str) -> dict:
    """The state row after a failed request: counted as a try, nothing else lost."""
    row = {f: "" for f in STATE_FIELDS} | {"appid": str(job.appid), "kind": job.kind, "points": "0"} | old
    return row | {"status": "error", "last_tried": stamp, "tries": str(_tries(old) + 1)}


# -- running -------------------------------------------------------------------

def run(todo: list[Job], client, key: str, state: dict, gp_dir: Path, now: datetime, budget: int, *,
        policy: Policy = Policy(), checkpoint: int = 100, max_consecutive_errors: int = 10,
        build_latest_file: bool = False,
        max_minutes: float | None = None, clock=time_monotonic) -> dict:
    day = now.date().isoformat()
    allowed = budget - used_today(gp_dir, day)
    if rate_limited_recently(gp_dir, now, policy.rate_limit_wait_hours):
        log.error("an earlier run was rate limited less than %g hours ago; not starting",
                  policy.rate_limit_wait_hours)
        allowed = 0
    start = client.requests_made
    stamp = now.replace(microsecond=0).isoformat()
    points: dict[str, list[dict]] = {k: [] for k in gp.KINDS}
    stats = collections.Counter()
    prefix, counters = now.strftime("%Y-%m-%dT%H%M%S"), {}
    began = clock()
    stopped, consecutive = "running", 0  # what a killed run leaves in runs.csv
    if not (gp_dir / LATEST_FILE).exists():
        if build_latest_file:
            build_latest(gp_dir)
        else:
            log.warning("no %s in %s: not kept this run (--build-latest builds it, with every followers "
                        "file in place)", LATEST_FILE, gp_dir)

    def save():
        _save_points(gp_dir, prefix, counters, points)
        save_state(gp_dir, state)
        # the run's row too, so a killed run still counts its requests toward today's budget
        row = {"date": day, "started_at": stamp, "requests": client.requests_made - start,
               "stopped": stopped, **{f: stats[f] for f in RUN_FIELDS if f in stats}}
        storage.replace_row(gp_dir / "runs.csv", {f: row.get(f, 0) for f in RUN_FIELDS}, RUN_FIELDS,
                            key="started_at")

    try:
        for i, job in enumerate(todo):
            if max_minutes is not None and clock() - began >= max_minutes * 60:
                stopped = "time"
                break
            left = allowed - (client.requests_made - start)
            if left <= 0:
                stopped = "budget"
                break
            try:
                res = gp.history(client, job.kind, job.appid, key, since=job.since, cursor=job.cursor,
                                 before=job.before, until=job.until, max_pages=min(MAX_PAGES, left))
            except Exception as e:  # noqa: BLE001 - recorded as a try; the game is retried later
                if isinstance(e, HTTPStatusError) and e.status == 429:
                    # The client already retried; a 429 that persists means the day's quota is used up.
                    # Not the game's fault, so it is not counted as a try.
                    log.error("rate limited (%s); stopping", e)
                    stopped = "rate_limited"
                    break
                state[(job.kind, job.appid)] = failed_row(job, state.get((job.kind, job.appid), {}), stamp)
                stats["errors"] += 1
                consecutive += 1
                log.warning("%s %s failed: %s", job.kind, job.appid, e)
                if consecutive >= max_consecutive_errors:
                    stopped = "errors"
                    break
                continue
            consecutive = 0
            # A pull cut short by the page cap or the budget keeps what it got and is resumed later.
            row = state[(job.kind, job.appid)] = pulled_row(job, state.get((job.kind, job.appid), {}), res,
                                                            stamp, now, policy)
            status = row["status"]
            if res.rate_limited:
                log.error("rate limited on a later page of %s %s; kept the pages before it, stopping",
                          job.kind, job.appid)
                stopped = "rate_limited"
            points[job.kind].extend({"appid": job.appid, job.kind: v, "observed_at": t.isoformat(),
                                     "fetched_at": stamp} for t, v in res.points)
            stats["jobs"] += 1
            stats[status] += 1
            stats["points"] += len(res.points)
            if stopped == "rate_limited":
                break
            if (i + 1) % checkpoint == 0:
                save()
                log.info("%d jobs, %d requests", stats["jobs"], client.requests_made - start)
        else:
            stopped = "done"
    except KeyboardInterrupt:
        stopped = "interrupted"
        log.info("interrupted, saving progress")
    finally:
        save()
    result = {"requests": client.requests_made - start, "stopped": stopped, **stats}
    log.info("run: %s", result)
    return result


def main(argv=None) -> int:
    p = base_parser(__doc__)
    p.add_argument("--gp-dir", type=Path, default=Path("_gp"),
                   help="state and fetched points (synced with gp/ in the public dataset in CI)")
    p.add_argument("--budget", type=int, default=int(os.environ.get("GP_DAILY_BUDGET") or 95),
                   help="requests allowed per UTC day, including earlier runs that day")
    p.add_argument("--gp-interval", type=float, default=float(os.environ.get("GP_INTERVAL") or 1.2),
                   help=f"seconds between requests to {gp.HOST} (GP_INTERVAL)")
    p.add_argument("--max-minutes", type=float, default=None,
                   help="stop between jobs once the run has lasted this long")
    p.add_argument("--checkpoint", type=int, default=100, help="jobs between saves (each save writes a part file)")
    p.add_argument("--players-share", type=float, default=float(os.environ.get("GP_PLAYERS_SHARE") or 0.25),
                   help="share of the requests left today that players get before any followers job")
    p.add_argument("--refresh-before", type=date.fromisoformat, default=None,
                   help="pull followers once more for launched and upcoming games last pulled before this "
                        "date (YYYY-MM-DD); the day the refresh starts; not later than today")
    p.add_argument("--dry-run", action="store_true", help="print the plan and exit")
    p.add_argument("--build-latest", action="store_true",
                   help=f"build a missing {LATEST_FILE} from followers/*.csv.gz; only with every day's file here")
    args = p.parse_args(argv)
    _, today = setup(args)
    now = datetime.now(timezone.utc)
    if args.today:
        now = datetime.combine(args.today, time(19), tzinfo=timezone.utc)
    if args.refresh_before and args.refresh_before > now.date():
        # a later date would pull every game again on each run, not once
        raise SystemExit(f"--refresh-before {args.refresh_before} is later than today ({now.date()})")

    snapshot = storage.read_csv(latest_snapshot_path(args.data_dir))
    history = storage.read_csv(args.data_dir / "history" / "games.csv")
    state = load_state(args.gp_dir)
    policy = Policy(players_share=args.players_share, refresh_before=args.refresh_before)
    used = used_today(args.gp_dir, now.date().isoformat())
    players_slots = int(max(args.budget - used, 0) * policy.players_share)
    todo = interleave(plan(snapshot, history, state, now.date(), policy), players_slots)
    by_priority = collections.Counter(j.priority for j in todo)
    log.info("%d jobs due: %s (0 players and resumes, 1 post-launch followers, 2 upcoming, 3 backfill, 4 refresh); "
             "budget %d, used today %d, players get the first %d", len(todo), dict(sorted(by_priority.items())),
             args.budget, used, players_slots)
    if args.dry_run:
        return 0
    key = os.environ.get("GP_API_KEY", "").strip()
    if not key:
        raise SystemExit("set GP_API_KEY to fetch, or use --dry-run")
    # A single 429 can be passing (seen 2026-10-11), so the client retries twice before giving up.
    client = Client(host_intervals={gp.HOST: args.gp_interval}, host_max_retries={gp.HOST: 2})
    stats = run(todo, client, key, state, args.gp_dir, now, args.budget, policy=policy,
                build_latest_file=args.build_latest, max_minutes=args.max_minutes, checkpoint=args.checkpoint)
    # Hitting the daily ceiling is an expected stop (progress is saved, the rest waits for
    # tomorrow), not a failure; errors and interruptions still fail the step.
    return 0 if stats["stopped"] in ("done", "budget", "rate_limited", "time") else 1


if __name__ == "__main__":
    raise SystemExit(main())
