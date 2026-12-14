# Games Popularity Premium Prep Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Get the Games Popularity (GP) collector ready for one premium month (full backfill, every launch's followers brought up to today) and for the free 100 a day after it.

**Architecture:** Player pulls seek straight to launch + 31 days with a handmade `cursor`, so each costs one request at any age. Followers stay newest first (one page holds 1,000 days). A daily budget share keeps players from starving followers. GP moves to its own fixed-time workflow with a retry run. Points go to per-save part files, so a 160,000-request run never rewrites a big file. Pushes to Hugging Face can move onto a newer head when nobody touched our files. A Pi script runs the bulk pull.

**Tech Stack:** Python 3.12+, pandas, pyarrow, huggingface_hub, pytest, GitHub Actions, bash on the Pi.

**Spec:** this plan's Context section (decisions made with the user on 2026-12-14).

## Context

- GP limits (api-docs and `https://games-popularity.com/api/swagger/v1/swagger.json`, 2026-12-14): free key 100 requests a day; premium ($10) 3 a second and 200,000 a day. No batch endpoint: every per-game call takes one app ID. History pages hold up to 1,000 points, newest first; `cursor` is a timestamp and returns older points.
- The cut landed 2026-10-25. Since then each run stops on a 429 at about 100, about 1 day in 5 is lost (a 429 on the first request, then `rate_limited_today` blocks the catch-up), and players (priority 0) took the whole budget, so no follower history came in after 2026-10-24.
- Our numbers: 66,254 launches since 2024-03-15, followers pulled for 6,050. Paid launches run 600 to 1,240 a week. Points per game so far: followers mean 104, players mean 292.
- User decisions: buy premium for one month, then drop back to free. In that month, pull every launch's followers up to today ("refresh"), plus players for every launch. Build and test first, then buy. `GP_DAILY_BUDGET` is already set to 95 (2026-12-14). No ongoing subscription and no other source (none free has follower history): after the month the follower fit keeps a fixed launch range (Task 8), and free requests all go to followers for new paid launches (players share 0).

## Global Constraints

- Work on branch `gp-premium-prep` (already created from `main` at 83f8115) in the main checkout.
- Python: `.venv/Scripts/python.exe`. Tests: `.venv/Scripts/python.exe -m pytest -q`.
- No requests to Games Popularity, Steam or Hugging Face from tests or while implementing. Use the existing fakes (`FakeGP`, `PagedGP`, `FakeClient`, `FakeApi`).
- Docs and docstrings: short, plain words, no em dashes.
- Keep existing state files readable: `state.csv` and `runs.csv` columns do not change.
- End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- At the end, open a pull request, wait for CI, and do not merge.

## Review Focus

- Two runs on one day, or a run that passes UTC midnight, must never overwrite each other's point files: names come from the run's start time plus a per-run counter (Task 3 test).
- A Pi push after the weekly publish committed `gp_parquet/` and the card must go through, and must refuse when `gp/state.csv` changed on the hub (Task 5 tests).
- State rows written by the old policy (players pulled at day 35 to 60, followers at day 8) must not be pulled again unless `--refresh-before` asks for it (Task 2 test).
- No budget left, or a share that rounds to 0 slots, must put every players job after the post-launch followers, not crash (Task 2 test).
- A monthly Parquet copy where one part file has an empty value column must keep the same column types as the other files (Task 4 test).

---

### Task 1: Seek a history pull to a chosen time

**Files:**
- Modify: `pipeline/gp.py` (`history`, module docstring)
- Test: `tests/test_gp.py`

**Interfaces:**
- Produces: `gp.history(client, kind, appid, key, *, since=None, cursor=None, before=None, until: datetime | None = None, max_pages=5) -> History`. `until` sets the first request's `cursor` to `until` written as `%Y-%m-%dT%H:%M:%SZ` (UTC). A resume `cursor` wins over `until`.

- [ ] **Step 1: Write the failing tests**

```python
def test_until_starts_the_pull_at_that_time():
    client = FakeClient([{"history": [{"players": 5, "added": "2024-10-01T10:00:00"}], "nextCursor": None}])
    gp.history(client, "players", 7, "K", until=utc(2024, 10, 2))
    assert client.calls[0][1]["cursor"] == "2024-10-02T00:00:00Z"

def test_a_resume_cursor_wins_over_until():
    client = FakeClient([{"history": [], "nextCursor": None}])
    gp.history(client, "players", 7, "K", cursor="2024-09-20T00:00:00.0000000Z", until=utc(2024, 10, 2))
    assert client.calls[0][1]["cursor"] == "2024-09-20T00:00:00.0000000Z"

def test_a_seek_with_no_points_is_null():
    client = FakeClient([{"history": [], "nextCursor": None}])
    assert gp.history(client, "followers", 7, "K", until=utc(2024, 10, 2)).status == "null"
```

Adapt `client.calls` to whatever `FakeClient` in `tests/test_gp.py` records.

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/Scripts/python.exe -m pytest -q tests/test_gp.py`
Expected: FAIL, `history() got an unexpected keyword argument 'until'`

- [ ] **Step 3: Add `until` to `history`.** "Null" means: no points, `since is None`, and not a resume (the caller's `cursor` was None). Add a docstring line: the cursor returns points older than the given time; whether the point exactly at it is included is not checked (the probe before buying checks it).

- [ ] **Step 4: Run all GP tests**

Run: `.venv/Scripts/python.exe -m pytest -q tests/test_gp.py`
Expected: PASS

- [ ] **Step 5: Commit** `gp: seek a history pull to a chosen time`

### Task 2: New pull policy (player seek, budget share, refresh)

**Files:**
- Modify: `pipeline/collect_gp.py` (`Policy`, `Job`, `plan`, new `interleave`, `run` passes `until`, `main`, module docstring)
- Test: `tests/test_collect_gp.py`

**Interfaces:**
- Consumes: `gp.history(..., until=...)` from Task 1.
- Produces:
  - `Policy` fields: `players_days: int = 32` (due from this age), `players_until_days: int = 31` (seek point), `players_share: float = 0.25`, `refresh_before: date | None = None`. Remove `players_window`. Players retry "no data" pulls only while the launch is at most `post_launch_window` (60) days old; after that only `status == "error"` rows are retried (the same split as followers jobs 1 and 3).
  - `Job.until: datetime | None = field(default=None, compare=False)`.
  - `interleave(jobs: list[Job], players_slots: int) -> list[Job]`: resume jobs (with a `cursor`) first, then the first `players_slots` players jobs, then priority 1 jobs, then the remaining players jobs, then everything else in `plan` order.
  - Priorities: 0 players and resumes, 1 post-launch followers, 2 upcoming, 3 backfill, 4 refresh of launched games (new).

Rules:
- Players: due for every launch since `backfill_since` aged `players_days` or more, never pulled, or retried as above. `since = midnight(launch - 1 day)` as today, `until = midnight(launch + players_until_days)`. Oldest launch first.
- Refresh: with `refresh_before` set, a launched game (since `backfill_since`, aged 8+ days) whose followers `last_pulled` date is before `refresh_before` gets a priority 4 job with `since = last_observed_at`. Gave-up rows are refreshed too. Upcoming games pulled before `refresh_before` are due in job 2 whatever their 60-day clock says. A resuming game gets no refresh job.
- Followers jobs 1, 2 and 3 are otherwise unchanged.
- `main`: `players_slots = int(max(budget - used_today, 0) * policy.players_share)`; it runs `interleave(plan(...), players_slots)`. Add `--refresh-before` (ISO date, into `Policy`) and `--players-share` (float, default from env `GP_PLAYERS_SHARE`, else 0.25, into `Policy`). After the premium month it is set to 0, so free requests all go to followers. Update the log line naming the priorities.

- [ ] **Step 1: Write the failing tests** (TODAY is 2026-10-20)

```python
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

def test_interleave_gives_players_their_share_then_followers():
    todo = cg.plan([], [launched(i, "2026-09-01") for i in (1, 2, 3)], {}, TODAY, POLICY)
    order = [(j.kind, j.appid) for j in cg.interleave(todo, players_slots=1)]
    assert order == [("players", 1), ("followers", 1), ("followers", 2), ("followers", 3), ("players", 2), ("players", 3)]
    assert [j.kind for j in cg.interleave(todo, players_slots=0)][:3] == ["followers"] * 3

def test_interleave_puts_resumes_first():
    state = {("followers", 9): {"appid": "9", "kind": "followers", "status": "partial", "points": "5", "tries": "0",
                                "last_pulled": "2026-10-19T19:00:00+00:00", "last_tried": "2026-10-19T19:00:00+00:00",
                                "last_observed_at": "2026-10-19T00:00:00+00:00", "resume_cursor": "2025-01-01T00:00:00Z",
                                "resume_before": "2025-01-02T00:00:00+00:00", "resume_since": ""}}
    todo = cg.interleave(cg.plan([], [launched(1, "2026-09-01")], state, TODAY, POLICY), players_slots=5)
    assert (todo[0].kind, todo[0].appid, todo[0].cursor) == ("followers", 9, "2025-01-01T00:00:00Z")
```

Also a `main --dry-run` test: with env `GP_PLAYERS_SHARE=0`, the logged or returned order puts every due players job after the post-launch followers jobs. Either expose the ordered list through a small helper that `main` calls, or check the log.

Then update or remove the old tests that pinned the 35 to 60 day players window and "players before follower catch-up": `test_players_pull_once_after_35_days`, `test_players_never_pulled_are_caught_up_until_day_60`, `test_players_with_no_data_are_retried_inside_the_post_launch_window` (keep its meaning with 60 days), `test_players_come_before_follower_catch_up`, `test_priorities_are_ordered_and_each_game_appears_once_per_kind`.

- [ ] **Step 2: Run and see the new tests fail**

Run: `.venv/Scripts/python.exe -m pytest -q tests/test_collect_gp.py`
Expected: FAIL on `until`, `interleave`, `refresh_before`

- [ ] **Step 3: Implement** the `Policy`, `Job`, `plan`, `interleave` and `main` changes above. `run` passes `until=job.until` to `gp.history`. Rewrite the module docstring's job list (0 players with seek, 1, 2, 3 as before, 4 refresh) and the budget-share rule.

- [ ] **Step 4: Run all collector tests**

Run: `.venv/Scripts/python.exe -m pytest -q tests/test_collect_gp.py tests/test_gp.py`
Expected: PASS

- [ ] **Step 5: Commit** `collect_gp: player seek, budget share for players, refresh-before`

### Task 3: Part files, time limit, lost-day fix, premium settings

**Files:**
- Modify: `pipeline/collect_gp.py` (`_save_points`, `run`, `rate_limited_today`, `main`, docstring)
- Test: `tests/test_collect_gp.py`

**Interfaces:**
- Produces:
  - Point files: `{kind}/{YYYY-MM-DD}T{HHMMSS}-{NNN}.csv.gz` with the run's start time and a per-run, per-kind counter from 001. Each save writes only the points since the last save and never reads or rewrites an earlier file. Old `YYYY-MM-DD.csv.gz` files stay as they are. Readers glob `*.csv.gz` and already drop repeated points.
  - `run(..., max_minutes: float | None = None, clock=time.monotonic)`: checked between jobs only (never mid-pull); stops with `stopped == "time"`.
  - `rate_limited_today` counts only rows with `stopped == "rate_limited"` and `jobs > 0`. A run whose first request got the 429 no longer blocks a later run that day.
  - `main`: `--budget` default `GP_DAILY_BUDGET` or 95; `--gp-interval` default `GP_INTERVAL` or 1.2; `--max-minutes` (default none); `--checkpoint` (default 100). Exit 0 for `done`, `budget`, `rate_limited` and `time`.

- [ ] **Step 1: Write the failing tests**

```python
def read_points(gp_dir, kind):
    return [r for f in sorted((gp_dir / kind).glob("*.csv.gz")) for r in storage.read_csv(f)]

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
```

Also: `main` exits 0 when the run stops on `time`; with `GP_DAILY_BUDGET` unset the budget is 95; `GP_INTERVAL=0.4` reaches the client's host interval. Switch every existing test that opens `followers/2026-10-20.csv.gz` or `players/2026-10-20.csv.gz` to `read_points`. Replace `test_rerun_on_the_same_day_does_not_duplicate_points` with the part-file test above. Keep `test_a_day_that_ended_rate_limited_does_not_start_again`, with `jobs > 0` in its row.

- [ ] **Step 2: Run and see them fail**

Run: `.venv/Scripts/python.exe -m pytest -q tests/test_collect_gp.py`
Expected: FAIL on file names, `max_minutes`, the 429 rule

- [ ] **Step 3: Implement.** `_save_points(gp_dir, prefix, counters, points)`, where `prefix` is `now` as `%Y-%m-%dT%H%M%S` and `counters` maps kind to the last number used. `latest_followers.csv` is still updated on each save. In the docstring, describe the new file names, the time limit and the 429 rule.

- [ ] **Step 4: Run the whole suite**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: PASS (site_data and features read the part files through their globs)

- [ ] **Step 5: Commit** `collect_gp: part files, time limit, a first-request 429 no longer loses the day`

### Task 4: Readers that load every GP file stay within memory

The premium month adds about 30 to 45 million rows (about 10 times today's). Two readers load all of them at once.

**Files:**
- Modify: `pipeline/publish_dataset.py` (`monthly`)
- Modify: `analysis/features.py` (`load_followers`)
- Test: `tests/test_publish.py`, `tests/test_features.py`

**Interfaces:**
- `monthly(...)` keeps its signature and output: same rows, order, columns and types. It writes each month with `pyarrow.parquet.ParquetWriter`, one source file at a time, so memory holds one file. The schema comes from the first file's `typed` frame.
- `load_followers(gp_dir)` keeps its output. It reads `appid, followers, observed_at, fetched_at` per file, drops empty values and turns both times into numbers before concatenating.

- [ ] **Step 1: Write the failing tests**

```python
def test_gp_month_from_several_part_files_matches_one_combined_frame(tmp_path): ...
    # two part files in 2026-12 plus one old day file; read the Parquet back:
    # rows in file-name order, dtypes equal to typed(...) of the combined CSVs, count returned per month

def test_a_part_file_with_an_empty_value_column_keeps_the_month_types(tmp_path): ...
    # second file's players column all empty: write succeeds, players column stays Int64

def test_load_followers_from_part_files_keeps_the_newest_fetch_of_a_point(tmp_path): ...
    # same (appid, observed_at) in two files with different fetched_at: the later fetch's value wins
```

Fill in the bodies with the helpers already in those test files.

- [ ] **Step 2: Run and see the first two fail** (the third may already pass; it pins behavior)

Run: `.venv/Scripts/python.exe -m pytest -q tests/test_publish.py tests/test_features.py`

- [ ] **Step 3: Implement** both changes.

- [ ] **Step 4: Run the whole suite**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: PASS

- [ ] **Step 5: Commit** `publish, features: stream GP files instead of holding them all`

### Task 5: Pushes that survive other commits

**Files:**
- Modify: `pipeline/hf_sync.py` (`push`, `main`, docstring)
- Test: `tests/test_hf_sync.py`

**Interfaces:**
- `push(api, repo_id, src, message, rebase: bool = False) -> str` returns the new commit id and writes it to `.hf_parent`, so a long job can push again and again.
- With `rebase=True` and the hub head not equal to `.hf_parent`: for every path being pushed, compare `api.get_paths_info(repo_id, paths, revision=..., repo_type="dataset")` at the parent and at the head (by `path` and `blob_id`, a missing file counts as a value). All equal: commit with the head as parent. Any different: `SystemExit` naming the changed paths and saying to pull again.
- CLI: `push --rebase`.

- [ ] **Step 1: Write the failing tests.** Extend `FakeApi` with `get_paths_info` (blob ids per revision) and make `create_commit` return an object with `.oid`.

```python
def test_push_records_the_new_commit_as_the_parent(tmp_path): ...
    # after push, .hf_parent holds the fake commit's oid; a second push uses it as parent_commit

def test_rebase_moves_onto_the_head_when_our_files_are_untouched(tmp_path): ...
    # head "def456" changed only gp_parquet/followers/2026-12.parquet: commit parent_commit == "def456"

def test_rebase_refuses_when_one_of_our_files_changed(tmp_path): ...
    # gp/state.csv blob differs between parent and head: SystemExit mentioning gp/state.csv, no commit

def test_push_without_rebase_still_uses_the_pulled_parent(tmp_path): ...
```

- [ ] **Step 2: Run and see them fail**

Run: `.venv/Scripts/python.exe -m pytest -q tests/test_hf_sync.py`

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run**

Run: `.venv/Scripts/python.exe -m pytest -q tests/test_hf_sync.py`
Expected: PASS

- [ ] **Step 5: Commit** `hf_sync: push records its commit and can move onto a newer head`

### Task 6: GP gets its own fixed-time workflow

**Files:**
- Create: `.github/workflows/collect-gp.yml`
- Modify: `.github/workflows/collect-daily.yml` (remove the GP steps, `GP_ON`, the `gp` input and the GP lines of its header comment)

**Interfaces:**
- Consumes: `collect_gp --max-minutes`, `hf_sync push --rebase`.

`collect-gp.yml`:
- `on`: `schedule` crons `"10 12 * * *"` (main) and `"10 16 * * *"` (retry; it only does work when the first run was cut by a first-request 429 or did not run), plus `workflow_dispatch`.
- `if: github.event_name == 'workflow_dispatch' || vars.COLLECT_GP == 'on'`.
- `concurrency`: `group: gp-dataset`, `cancel-in-progress: false`, `queue: max`.
- `timeout-minutes: 120`. Steps: check out `main`, check out `data` into `_data`, set up Python 3.12 with pip cache, `pip install ".[hf]"`, then the pull and build-latest block copied from today's `collect-daily.yml`, without the two `--file gp/<kind>/$day.csv.gz` lines (part files need no merge). Run `exec python -m pipeline.collect_gp --data-dir _data --gp-dir _hf/gp --max-minutes "${GP_MAX_MINUTES:-100}" $build`, with env `GP_API_KEY`, `GP_DAILY_BUDGET`, `GP_INTERVAL`, `GP_MAX_MINUTES`, `GP_PLAYERS_SHARE` from secrets and vars. Save step: `if: always()`, push with `--rebase` when `_hf/.hf_parent` exists.
- Header comment: what it does, the switches (`COLLECT_GP`, `GP_DAILY_BUDGET` default 95, `GP_INTERVAL` default 1.2, `GP_MAX_MINUTES` default 100, `GP_PLAYERS_SHARE` default 0.25), and why the time is fixed (GP's quota seems to be a rolling 24 hours; the snapshot's length used to move the start).

- [ ] **Step 1: Write both files.**
- [ ] **Step 2: Check they parse**

Run: `.venv/Scripts/python.exe -c "import yaml,sys; [yaml.safe_load(open(p, encoding='utf-8')) for p in sys.argv[1:]]; print('ok')" .github/workflows/collect-gp.yml .github/workflows/collect-daily.yml`
Expected: `ok`. Also `grep -n "GP_\|gp" .github/workflows/collect-daily.yml` shows no GP step left.

- [ ] **Step 3: Commit** `workflows: Games Popularity in its own fixed-time workflow with a retry run`

### Task 7: Pi bulk script and docs

**Files:**
- Create: `scripts/server/run_gp_bulk.sh`
- Modify: `scripts/server/README.md` (new section 6 and a table row), `docs/endpoints.md` (GP section), `docs/roadmap.md`

`run_gp_bulk.sh` (bash, `set -euo pipefail`, same venv setup as `run_history_backfill.sh`):
- Env: `REPO` (default two folders up), `ENV_FILE` (default `$REPO/.env`, loaded with `set -a`; must give `GP_API_KEY`, `HF_TOKEN`, `HF_DATASET_REPO`), `DATA_DIR` (default `$HOME/steam-launch-data`, a `--depth 1` clone of the `data` branch), `GP_ROOT` (default `$REPO/_gp_bulk`), `GP_BUDGET` (default 190000), `GP_INTERVAL` (default 0.4), `CHUNK_MINUTES` (default 60), `REFRESH_BEFORE` (required ISO date, the premium start day).
- First run: if `$GP_ROOT/.hf_parent` is missing, `hf_sync pull --dest "$GP_ROOT" --require gp/state.csv --file gp/runs.csv --file gp/latest_followers.csv`.
- Loop: refresh the data clone (`git -C "$DATA_DIR" fetch --depth 1 origin data && git -C "$DATA_DIR" reset --hard FETCH_HEAD`); run `collect_gp --data-dir "$DATA_DIR" --gp-dir "$GP_ROOT/gp" --budget "$GP_BUDGET" --gp-interval "$GP_INTERVAL" --max-minutes "$CHUNK_MINUTES" --checkpoint 2000 --refresh-before "$REFRESH_BEFORE"`; then `hf_sync push --rebase --src "$GP_ROOT"`. Read the last `stopped` in `$GP_ROOT/gp/runs.csv`: `done` exits 0; `time` loops at once; `budget` or `rate_limited` sleeps 1 hour; anything else sleeps 5 minutes. A failed push stops the script with a message (fix by hand, never overwrite).

README section 6: before (premium bought; `COLLECT_GP` off so only one writer; `.env` on the Pi; clone the data branch); start (`systemd-run --user --unit=gp-bulk env REFRESH_BEFORE=YYYY-MM-DD scripts/server/run_gp_bulk.sh`); watch (`sudo journalctl _SYSTEMD_USER_UNIT=gp-bulk.service -f`); after (`COLLECT_GP` on, `GP_INTERVAL=0.4` and `GP_DAILY_BUDGET=20000` for the rest of the month); drop back (`GP_DAILY_BUDGET=95`, `GP_PLAYERS_SHARE=0`, delete `GP_INTERVAL`, set `FOLLOWER_TO` as in Task 8). Table row: about 165,000 requests, about 18 h at 2.5 a second.

`docs/endpoints.md` GP section: limits as of 2026-12-14, no batching, `cursor` seeking, the endpoints new since October (`/game/reviews`, `/game/price`, `/game/top-wishlist`, `/game/top-sellers`, `/game/latest`, `/apps-list`, `/top-wishlist`, `/top-sellers`, undocumented `/game/details`), the 1-in-5 lost days and the fix, and the spec URL. Drop the old "about 1,000 a day" lines.

`docs/roadmap.md`: "Where things stand" (the cut, the starved followers, this PR), "Decisions already made" (the new GP policy and the one premium month), "Next steps" (probe, buy, bulk, drop back), "Things only you can do" (buy after merge and probe, the variables above).

- [ ] **Step 1: Write the script.** Run `bash -n scripts/server/run_gp_bulk.sh`. Expected: no output.
- [ ] **Step 2: Write the docs.** Run `grep -n "—" scripts/server/README.md docs/endpoints.md docs/roadmap.md pipeline/collect_gp.py pipeline/gp.py pipeline/hf_sync.py`. Expected: no new hits.
- [ ] **Step 3: Run the whole suite.** Expected: PASS.
- [ ] **Step 4: Commit** `Pi bulk script and docs for the premium month`

### Task 8: An end date for the follower fit's range

After the premium month, free requests cover only about half of new launches. So the follower fit gets a fixed range, from `FOLLOWER_FROM` to the last launch the backfill covered, and stays complete.

**Files:**
- Modify: `analysis/model.py` (`FOLLOWER_TO`, `follower_fits`, the hype caveat in `CAVEATS` if it names the range)
- Modify: `docs/methods.md`, `docs/methods.zh.md` (the follower bullet in the checks list)
- Test: `tests/test_model.py`

**Interfaces:**
- `FOLLOWER_TO: date | None = None` next to `FOLLOWER_FROM`, with the comment `# last launch day of the one-time follower backfill; None: no end yet`. `follower_fits` keeps launches with `FOLLOWER_FROM <= launch_date <= FOLLOWER_TO` (no upper bound when None) and adds `"range_from"` and `"range_to"` (ISO strings, `range_to` None when open) to its output. Everything else in the output keeps its meaning, now within the range.
- Setting the real date is a one-line follow-up after the premium month, not part of this PR.

- [ ] **Step 1: Write the failing test**

```python
def test_follower_fit_range_ends_at_follower_to(monkeypatch):
    # a frame with launches before, inside and after the range, all with log_followers
    monkeypatch.setattr(model, "FOLLOWER_TO", date(2026, 6, 30))
    out = model.follower_fits(frame, free=False, competition=...)
    assert out["range_to"] == "2026-06-30"
    assert out["eligible"] == <count of launches from 2024-06-01 to 2026-06-30>
    assert out["launches_to"] <= "2026-06-30"
```

Build `frame` with the helpers already in `tests/test_model.py`. With `FOLLOWER_TO` None, `range_to` is None and `eligible` counts every launch from `FOLLOWER_FROM`.

- [ ] **Step 2: Run and see it fail**

Run: `.venv/Scripts/python.exe -m pytest -q tests/test_model.py`

- [ ] **Step 3: Implement.** Then change the last sentence of the follower bullet in `docs/methods.md` to:

> This fit stays preliminary until 90% of launches in its range have a follower count. The range starts in June 2024. After the one-time follower backfill, it ends at the last launch the backfill covered, because later launches get follower counts only as the free limit allows.

In `docs/methods.zh.md`, put a faithful translation in the same place, in the style of the sentences around it.

- [ ] **Step 4: Run the whole suite and the site tests**

Run: `.venv/Scripts/python.exe -m pytest -q` and, in `site/`, `npm test`
Expected: PASS (the Methods page tests read `docs/methods*.md`)

- [ ] **Step 5: Commit** `model: an end date for the follower fit's range`

---

## Before buying (done by the controller, not an implementer)

Uses at most 5 free requests from the PC, after the day's job (budget 95):
1. `/game/players/{old 2024 launch}?cursor=<launch + 31 days>`: are hourly points around launch still there? If they were thinned, set `players_days` back to a 35 to 60 day window before the bulk.
2. `/game/followers/{id}?cursor=<a point's exact time>`: is that point included? Note it in `docs/endpoints.md`.
3. `/game/top-wishlist/{a big recent launch}`: point spacing and how far back it goes.
4. `/top-wishlist`: how many places the chart has.
5. `/game/latest/{id}`: the shape of `wishlist`.

Items 3 to 5 decide whether wishlist rank history joins the premium month. That would be a separate small plan.
