# Roadmap and status

Last updated: 2026-12-14.

Two plans have run in parallel:
- **The build plan** (Phases 0 to 4): endpoints, data pipeline, analysis, website, agent.
- **The pipeline audit** (Phases 1 to 7): audit, other data sources, costs, Hugging Face,
  research readiness, implementation, deliverables.

The audit's implementation phase is how the build plan's Phase 1 got finished. Every phase
ends with a report, and the next one starts only after a go-ahead.

| Plan | Phase | Status |
|---|---|---|
| Build | 0. Endpoint discovery | done 2026-10-10 |
| Build | 1. Data pipeline | PRs #1 to #15 merged; scheduled jobs on since 2026-10-12; reported 2026-10-12 in [pipeline-report.md](pipeline-report.md) |
| Audit | 1 to 5. Audit, sources, costs, Hugging Face, research readiness | reported 2026-10-11 |
| Audit | 6. Implementation | [PR #13](https://github.com/wyc79/steam-launch-window/pull/13) merged 2026-10-12; fixes from the first Games Popularity run in [PR #14](https://github.com/wyc79/steam-launch-window/pull/14), merged 2026-10-12 |
| Audit | 7. Deliverables | reported 2026-10-12 in [pipeline-report.md](pipeline-report.md), together with the build Phase 1 report |
| Build | 2. Analysis | built: site data and reference numbers (PR #18), the model (PR #19), free games count all reviews (PR #20), reviews by language sample (PR #21). The free recount (data commit 8593cd4) and the language sample (eff1bc5) are in, the model was rerun (79cca10), and the language sample is written up in Phase 3 step 5. See [phase2-plan.md](phase2-plan.md) and [methods.md](methods.md) |
| Build | 3. Website | plan decided 2026-10-13 in [phase3-plan.md](phase3-plan.md) (PR #22); step 1 merged in PR #23; step 2 merged in PR #24; step 3 merged in PR #25; step 4 part 1 merged in PR #26; step 4 part 2 merged in PR #27; Trends, now section 01, merged in PR #28; step 5 Methods page built in PR #29; the most anticipated list in Competition ahead built in PR #30; step 6 deploy workflow built in PR #31, live since 2026-10-14 (docs in PR #32). Since then, merged: links off the site open in a new tab (PR #33); the week list and Most anticipated say where each picked tag sits, such as "tag 6 of 20" (PR #34); a Chinese site with a language switch and a Chinese Methods page (PR #35); Chinese event names (PR #36); History moved after Competition ahead, so the order is 01 Trends, 02 Competition ahead, 03 What history says, 04 Typical for this time of year (PR #37). In review: a "Demo available" mark in the week list (PR #38). Left: the rest of the live-site review |
| Build | 4. Agent and Worker | not started |

## Where things stand

**Code:**
- `main`: every Steam collector, the Games Popularity collector, the events file and
  checker, the Hugging Face publisher, and the Phase 2 analysis (`analysis/`).
- Review counts use `IUserReviewsService/GetAppReviews` (Steam retires `appreviews` on
  **2026-10-22**). Paid games count reviews from Steam purchases. Free games count all
  reviews (PR #20), because almost nobody "buys" a free game on Steam.
- PR #23 (Phase 3 step 1, merged): the daily job keeps `gp/latest_followers.csv` (newest follower
  count per game); a weekly `model` workflow writes `site/model.json` to the data branch;
  the free model is fitted only once 95% of free launches are recounted, and one group's
  failure no longer loses the other's results.
- The site (Phase 3) is live in English and Chinese. The Chinese page uses Steam's own
  Chinese tag names: the daily job saves them as `name_schinese` in `tags.csv` (PR #35).
- PR #38 (open, in review): the daily job also looks up each linked demo's release date
  (`demo_release_ts` in `upcoming/apps.csv`, `demos_ok` in `upcoming/runs.csv`). The 21:47
  catch-up redoes the snapshot when `ranking_ok` or `demos_ok` is not 1. The week list marks
  games whose demo is out.

**Model findings (paid games, about 67,800 launches):** launching in a seasonal sale goes
with about 37% fewer 30-day reviews; in a themed fest matching your tags, about 45% fewer;
a demo out by the last Next Fest, about 71% more than one out after it. Weekly competition
is small at most and mostly general crowding. Chinese holidays are shown only as unconfirmed
context for games with Simplified Chinese. The model was rerun after the free recount: the
free model was fitted on 2026-10-13 (status ok; its sales and themed fests show no clear
difference, and its US holiday dips are not confirmed by the chance test).

**Data branch** (`origin/data`): daily upcoming snapshots since 2026-10-11, and
`history/games.csv`: 83,219 rows (launches 2022-01-01 to 2026-10-10).

**Raspberry Pi (2026-10-12 to 13):** `scripts/server/run_review_jobs.sh` recounted
all reviews for the free launches, then counted reviews by language for 1,000 paid launches.
Both are on the data branch (2026-10-13; the language sample in commit eff1bc5). Log:
`~/review-jobs.log`. For a later run, copy back `games.csv`, `reviews_by_language.csv` and
`language_sample_games.csv` to `_data/history/`
on the PC (steps in [scripts/server/README.md](../scripts/server/README.md), section 5).
The PC and the Pi share one public IP: no heavy Steam traffic from the PC while it runs,
and nothing on either machine may call steamcommunity.com.

**GitHub Actions switches** (repository variables):
- On: `COLLECT_DAILY`, `COLLECT_GP`, `PUBLISH_DATASET`, `ENDPOINT_CHECK`, `MODEL_RUN`,
  `DEPLOY_SITE` (since 2026-10-14, with Pages set to GitHub Actions)
  (first run 2026-10-13 wrote `site/model.json`; a rerun after the free recount fitted the
  free model the same day).
- `COLLECT_HISTORY` is on again since 2026-10-13 (it was off while the Pi ran).
- Other: `HF_DATASET_REPO`. Secrets: `STEAM_API_KEY`, `HF_TOKEN`, `HF_DATASET_REPO`,
  `GP_API_KEY`.
- GitHub runs schedules in UTC and can start them hours late, so the weekly publish starts
  when the history run ends, not on its own cron.

**Games Popularity cut (2026-10-25):** the free key now gets 100 requests a day.
About 1 run in 5 got a 429 on its first request and lost the day. Players took the
whole budget, so no follower history came in after 2026-10-24. Followers are known
for 6,050 of 66,254 launches since 2024-03-15. `GP_DAILY_BUDGET` was set to 95 on
2026-12-14. Branch `gp-premium-prep` (this PR) fixes the collector: players seek
to launch + 31 days (one request), they get a share of the budget
(`GP_PLAYERS_SHARE`, default 0.25) and followers get the rest, paid launches first;
`--refresh-before` brings every game's followers up to date once; GP has its own
workflow at 12:10 UTC with a retry at 16:10; and the publisher and features read GP
files one at a time. `scripts/server/run_gp_bulk.sh` runs the premium month on the Pi.

**Followers:** from the **Games Popularity API** (games-popularity.com). It reports the
same number as Steam's community page (median gap 0.06% on 122 games) and gives each game's
daily history back to 2024-03-15 in one request. Steam's community site blocks the IP after
about 60 requests, so it is not used. The owner allowed republishing on 2026-10-12, within
the limits on their page, and said free limits would be cut and a paid plan added; the limits were cut on 2026-10-25.
The first two manual runs (2026-10-12) used about 1,630 requests with no 429.

**Hugging Face:** `strikeoo/steam-launch-data` (public). The weekly publish writes the
Parquet files (with a monthly Parquet copy of `gp/` in `gp_parquet/`, for the dataset
viewer) and the card; the daily job writes Games Popularity data under `gp/`. The
private `steam-launch-gp` dataset was copied over and deleted on 2026-10-12.

**Events:** `data/events.yaml` has 308 audited entries. The 2027 China holidays are
estimates; the weekly events check fails as a reminder around Nov 7, 2026.

## Decisions already made

- Only Steam's public endpoints, plus Games Popularity for followers and players.
  No SteamDB scraping. No logged-in accounts.
- Wishlist rank is the main hype signal. Followers are second.
- Followers need not be fresh. Trend and history matter more, since this is not a tracking tool.
- Games Popularity policy on the free key (95 requests a day, setting `GP_DAILY_BUDGET`),
  in this order: resumes; the players share of the budget (`GP_PLAYERS_SHARE`, 0.25
  until the premium month ends, then 0); every followers job (post-launch followers put
  paid launches first, then oldest); then the remaining players. Players seek to launch
  plus 31 days, one request at any age.
- One premium month ($10: 3 requests a second, 200,000 a day), then back to free. No
  ongoing subscription, and no free source has follower history. In the month, every
  launch's followers are brought up to date once and every launch gets players. After it,
  the follower fit keeps a fixed launch range (`FOLLOWER_TO`) and free requests go to
  followers for new paid launches.
- Games Popularity data is public, under `gp/` in the same dataset. The daily job keeps it
  there directly; it is not on the data branch.
- The data branch is the source of truth for Steam data. Hugging Face is a weekly copy
  rebuilt from it, plus the Games Popularity folder.
- Long one-off jobs run on the Pi. GitHub Actions only does small daily and weekly steps.
- The Steam snapshot stays daily. A missed day of release dates and ranks is lost for good.
- The website is static, at `wyc79.github.io/steam-launch-window`. The browser does the
  tag filtering; a Worker is only for the Phase 4 agent.

## Next steps, in order

0. **Premium month** (after this PR is merged): probe with at most 5 free requests (old
   hourly player data still kept; whether the cursor point itself is included; the shape
   of wishlist rank history; how deep `/top-wishlist` goes; the wishlist field of
   `/game/latest`), buy, run `run_gp_bulk.sh` on the Pi (about 165,000 requests, about
   18 h), then drop back and set `FOLLOWER_TO` (README section 6 of `scripts/server`).

1. **Phase 3 step 6:** the site is live (PR #31, first deploy 2026-10-14); PRs #33 to #37
   followed. Review and merge PR #38 (the demo mark). The first daily run after the merge
   fills `demo_release_ts`; until then the live site shows no demo marks. Finish the
   live-site review. The next model run also writes `demo_with_fest` (PR #27).
2. **Around 2027-01-10:** calibrate the niche trend line on daily snapshots against launches
   (13 weeks of snapshots by then), then decide whether to show it.
3. **After a few months of weekly history runs:** measure how many games Steam removes per
   quarter (rows whose `last_listed` stops) and correct or recalibrate the Trends chart, whose
   older quarters miss games removed before October 2026. Trends already counts only rows the
   newest listing run still lists (`listed` in `history.json`, from `analysis/site_data.py`),
   so removals after that do not inflate the later quarters.
4. **Revisit follower views once follower coverage grows.** The follower fit becomes the
   headline at 90% coverage of eligible launches; on 2026-10-13 coverage was 1.3% (one week of
   August 2026 launches). The site shows no follower estimates in the most anticipated list,
   and the weekly follower totals in `lib/heatmap.js` stay unused until then.
5. **Phase 4: agent and Cloudflare Worker,** free tier only. For Chinese users, the agent
   also gets a Tencent Cloud SCF function in a mainland China region (Workers are often
   slow or blocked there; GitHub Pages works). Check the SCF billing page once when
   setting it up. The page and Methods are already in Chinese (PRs #35 and #36).
6. **Later, decide whether to match only the top 10 tags everywhere.** It fits the model
   and drops weak matches, but changes every count. Today a tag matches anywhere in a
   game's up to 20 tags; the week list puts top 10 matches first and shows each picked
   tag's place.

Optional later, on the Pi: first-day and first-week review counts for all launches since
2022 ([scripts/server/README.md](../scripts/server/README.md), section 4).

## What only you can do

| When | What |
|---|---|
| now | Drop the token's user-wide write scope; remove the Pi backfill service (`systemctl --user disable --now steam-history-backfill`) |
| after the merge | Buy one premium month and run the 5-request probe first. Variables: `COLLECT_GP` off during the bulk run, then on with `GP_INTERVAL=0.4` and `GP_DAILY_BUDGET=20000` for the rest of the month; after the month `GP_DAILY_BUDGET=95`, `GP_PLAYERS_SHARE=0`, delete `GP_INTERVAL`, and set `FOLLOWER_TO` |
| any time | Check the "Data rights" wording on the dataset card, with the Games Popularity credit |
| Phase 4 | Set up the Tencent SCF function (mainland region) for the agent's China endpoint |
| around Nov 7 | Replace the 2027 China holiday estimates when the official dates are out |

## Risks to watch

- **Games Popularity is one small site** with no stated service level. If it goes away,
  followers fall back to a few manual community checks a day, and wishlist rank carries the
  hype signal alone. Its free limit is now 100 a day (since 2026-10-25); the catch-up queues
  take long, so one premium month does the backfill.
- **Steam endpoints change.** The weekly endpoint check catches most of it.
- **GitHub disables scheduled workflows** in public repos after 60 days without activity.
  It is not verified whether bot commits count. GitHub emails before it happens.
- **Reviews are a stand-in for sales,** and history is today's view of the past.
  The README's Limitations section says so.
