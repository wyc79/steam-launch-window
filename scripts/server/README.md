# Long one-off jobs on a server

Some jobs are too long for GitHub Actions or a laptop. They run once on an
always-on Linux box (e.g. a Raspberry Pi); after that, Actions only do the
small daily and weekly increments.

| Job | Requests | Time | Service |
|---|---|---|---|
| History backfill: 30-day review counts and the hidden Early Access check | about 70,000 | about 20 h at 1/s | `steam-history-backfill` |
| Optional: first-day and first-week review counts for all launches since 2022 | about 100,000 | about 2 to 3 days | none, a one-off command (section 4) |
| Free-game recount, then reviews by language for 1,000 launches | about 27,000 | about 7 to 8 h | none, `run_review_jobs.sh` (section 5) |
| Games Popularity premium month: followers up to date, players for every launch | about 165,000 | about 18 h at 2.5 a second | none, `run_gp_bulk.sh` (section 6) |
| ~~First follower scrape~~ | retired 2026-10-11 | | `steam-follower-scrape` |

The follower scrape is retired: steamcommunity.com blocked the IP for 8+ hours
after about 60 requests. Followers now come from Games Popularity in the daily
GitHub Actions job, which does not use this box. Do not request steamcommunity.com
from this network while the block may still be on.
All jobs need Python 3.11+ and git.

**Steam retires the old reviews endpoint (`appreviews`) on 2026-10-22.** Code from
before PR #13's review fixes still calls it. Any review job still running then must
be stopped, updated (`git pull`; the fix is on `main` since 2026-10-12) and restarted, or games it reaches
may be marked as having no review data (how the old endpoint fails is not known). The CSV and its checkpoints
work with both versions, so the restart goes on where it stopped.

## 1. Get the code

```bash
cd ~
git clone https://github.com/wyc79/steam-launch-window.git
cd steam-launch-window
```

Already cloned? `git checkout main && git pull`.

## 2. History backfill

To continue a backfill started elsewhere, stop it there (Ctrl+C saves),
then copy its `games.csv` over first:

```bash
mkdir -p ~/steam-launch-window/_data/history
# from the other machine:
scp _data/history/games.csv <user>@<server>:steam-launch-window/_data/history/
```

Without that file the script first lists all games since 2022 (about 5 minutes).

```bash
cd ~/steam-launch-window
mkdir -p ~/.config/systemd/user
cp scripts/server/steam-history-backfill.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now steam-history-backfill
```

It stops by itself when every game is done ("backfill complete").

## 3. First follower scrape (retired)

Kept for reference only. `run_follower_scrape.sh` and its service still work,
but do not start them: the community site blocks this IP for many hours.

## 4. Optional: first-day and first-week review counts

After the history backfill is merged and this box runs the current `main`, this
fills `reviews_1d` and `reviews_7d` for every launch since 2022 (two requests per
game with any reviews in its first 30 days; games with none get 0 without a request):

```bash
cd ~/steam-launch-window && git pull
.venv/bin/python -m pipeline.collect_history --skip-listing --early-since 2022-01-01   --budget-minutes 1440 --fail-if-incomplete
```

Rerun it until it exits with 0. Then copy `history/games.csv` back as in "When they are done".

## 5. Free-game recount and reviews by language

Free games' review counts used to include only Steam purchases (almost none for a
free game); the first job counts them again with everyone's reviews. The second
counts first-month reviews per language for 1,000 paid launches (half with
Simplified Chinese), to check whether Chinese localization changes who reviews.
They run one after the other, since they share Steam's review API and this IP.

Before starting:
- Turn off the weekly history job on GitHub (repository variable
  `COLLECT_HISTORY=off`), so it does not write `history/games.csv` at the same time.
- Make sure the old backfill service is off
  (`systemctl --user disable --now steam-history-backfill`), or a reboot starts a
  second writer.
- While it runs, send no heavy Steam traffic from other machines on this network.

```bash
cd ~/steam-launch-window
git checkout main && git pull
git fetch origin data
mkdir -p _data/history
git show origin/data:history/games.csv > _data/history/games.csv
nohup scripts/server/run_review_jobs.sh > ~/review-jobs.log 2>&1 &
tail -f ~/review-jobs.log
```

It ends with `all review jobs complete`. If the recount fails or gives up, the
language sample does not start; the log says why.

After a reboot or a stop, run only the `nohup` line again: both jobs go on where
they stopped (running the whole block would replace `games.csv` and lose the
recount's progress). To stop it, end the script before the Python job, or the
script starts the job again: `pkill -f run_review_jobs.sh; pkill -f "pipeline\."`.

When it is done, copy both files back and commit them to the data branch, and
set `COLLECT_HISTORY=on` again:

```bash
scp <user>@<server>:steam-launch-window/_data/history/games.csv _data/history/
scp <user>@<server>:steam-launch-window/_data/history/reviews_by_language.csv _data/history/
scp <user>@<server>:steam-launch-window/_data/history/language_sample_games.csv _data/history/
```

## 6. Games Popularity premium month

One month of the paid plan (3 requests a second, 200,000 a day) fills the gaps
the free limit left: every launch's followers brought up to date once, and
players for every launch. Then the key drops back to the free 100 a day.

Before starting:
- Buy the premium month and probe first (`docs/roadmap.md`, next steps).
- Turn off the daily GP workflow (repository variable `COLLECT_GP=off`), so only
  this script writes `gp/`.
- Put `GP_API_KEY`, `HF_TOKEN` and `HF_DATASET_REPO` in `~/steam-launch-window/.env`.
- Clone the data branch (the collector reads launches from it):

```bash
git clone --depth 1 -b data https://github.com/wyc79/steam-launch-window.git ~/steam-launch-data
```

Start (`REFRESH_BEFORE` is the day premium starts, UTC):

```bash
cd ~/steam-launch-window && git pull
systemd-run --user --collect --unit=gp-bulk env REFRESH_BEFORE=YYYY-MM-DD "$HOME/steam-launch-window/scripts/server/run_gp_bulk.sh"
```

If a start says the unit already exists, run `systemctl --user reset-failed gp-bulk` first.

It collects for an hour, pushes `gp/` to Hugging Face, and repeats until
`collect_gp` stops with `done` ("bulk run complete").

- After a stop or reboot, start it again: it goes on from `_gp_bulk` and first
  pushes what it has.
- If a push stops it naming `gp/state.csv` or `gp/runs.csv`, another writer ran
  (the Actions job). Turn `COLLECT_GP` off, move `_gp_bulk` aside
  (`mv _gp_bulk _gp_bulk.old`), and start again: it pulls the hub copy and
  redoes at most the last chunk. Never overwrite the hub copy.
- The same fix applies when a first pull was cut off (`_gp_bulk` has files but
  no `.hf_parent`).
- Each checkpoint buffers about 450 MB of player points at 2000. Check
  `free -h`, and set `GP_CHECKPOINT=500` when the Pi has under 2 GB free.
- The weekly publish can fail if a GP push lands during its upload. Run the
  publish again.

Watch:

```bash
sudo journalctl _SYSTEMD_USER_UNIT=gp-bulk.service -f
```

After it is done, for the rest of the paid month: `COLLECT_GP=on`,
`GP_INTERVAL=0.4` and `GP_DAILY_BUDGET=20000`.

When the month ends, drop back: `GP_DAILY_BUDGET=95`, `GP_PLAYERS_SHARE=0`,
delete `GP_INTERVAL`, and set `FOLLOWER_TO` in `analysis/model.py` to the
newest launch day whose followers were pulled when the month ends (about 8 days
before the end), so the follower fit keeps a fixed range.

## Keep them running after logout and reboots

```bash
sudo loginctl enable-linger "$USER"
```

## Watch them

```bash
systemctl --user status steam-history-backfill --no-pager
sudo journalctl _SYSTEMD_USER_UNIT=steam-history-backfill.service -f
```

On Raspberry Pi OS your user may not be able to read its own journal;
`sudo` (as above) or `sudo usermod -aG systemd-journal $USER` fixes that.

## When they are done

Copy the results back to the machine that commits the data branch:

```bash
scp <user>@<server>:steam-launch-window/_data/history/games.csv _data/history/
```

Then remove the service:

```bash
systemctl --user disable --now steam-history-backfill
```
