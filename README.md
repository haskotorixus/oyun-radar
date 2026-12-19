# Oyun Radar

A personal research tool that collects data from Twitch, Kick and Steam every day and stores it in a
local SQLite database. The long-term goal is a weekly report on which game genres are rising, what
players complain about, and where a solo developer could find a gap. There is a special focus on
Turkey (Turkish-language streams and Turkish Steam reviews), alongside the global picture.

> **Status:** Phase 1 (collector + SQLite), step 9 of 9: every collector works (Twitch, Kick,
> Steam players, Steam reviews, SteamSpy), games are linked across the platforms, one command
> runs every source that is due, and Windows Task Scheduler starts it every hour.

## Only official APIs are used

All data comes from official, documented APIs. No website scraping and no private or internal
endpoints.

## Data sources

| Source | What is collected | How often |
|---|---|---|
| Twitch (Helix API) | Top games, viewers and channels per game (all languages and Turkish) | Every 4 hours |
| Kick (public API v2) | Every Turkish live stream, grouped by category: viewers and channels | Every 4 hours |
| IGDB | Mapping from Twitch games to Steam app IDs (Kick categories are linked to Twitch games by name) | Every 4 hours, after Twitch and Kick |
| Steam Web API | Current player counts | Every 4 hours |
| Steam reviews (Web API) | New reviews (all languages and Turkish) | Daily |
| SteamSpy | Estimated owners, price, tags | Weekly |

Intervals and limits can be changed in `config.toml`.

## Requirements

- Windows 11 (other systems should work, but scheduling is set up for Windows Task Scheduler)
- [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 automatically if needed)

## Setup

```powershell
git clone <this repository>
cd oyun-radar
uv sync
copy .env.example .env
```

Then fill in `.env`:

- `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`: create an application in the
  [Twitch developer console](https://dev.twitch.tv/console). The same credentials are used for IGDB.
- `KICK_CLIENT_ID`, `KICK_CLIENT_SECRET`: create an application in Kick's developer settings.

Steam and SteamSpy do not need keys. `.env` is ignored by git and must never be committed.

## Usage

Create the database with empty tables (safe to run more than once):

```powershell
uv run python -m radar.collect --init-db
```

The database is written to `data/radar.db`. Collected data, including review texts, is never
committed to this repository.

### Collecting everything that is due

```powershell
uv run python -m radar.collect           # every source that is due
uv run python -m radar.collect --force   # every source now, due or not
```

This is the command the scheduler runs. Sources run in this order: Twitch, Kick, IGDB linking
(so new Kick categories get linked), Steam players (so newly found Steam apps are measured),
Steam reviews, SteamSpy.

- **Due or not:** each call looks at the `runs` table. A source is due when its last
  successful run started at least its interval ago (`[schedule]` in `config.toml`: 4 hours for
  Twitch, Kick, IGDB and Steam players, 24 hours for reviews, 7 days for SteamSpy), minus
  `grace_minutes` (30). The grace keeps a source from skipping a turn when the scheduler fires a
  little early, or when the source started late in the previous call because the sources
  before it took long. A source that is not due is recorded as `skipped`. A failed run does
  not count: a source whose scheduled run failed stays due, and runs again at the next call.
- **Errors:** each source runs on its own. If one fails (after the retries for 429 and 5xx),
  the error is logged and recorded in `runs`, nothing of that source is written, and the next
  source still runs. The exit code is 1 if any source failed, so Task Scheduler shows it.
- **`runs` table:** one row per source per call, with start and end time (UTC), status
  (`ok`, `error`, `skipped`), rows written and the error message. A run that was killed halfway
  stays as `error` with "did not finish".
- **Logs:** written to the console and to `logs/collect-YYYY-MM-DD.log`, with the full
  traceback of any error, and a summary table at the end.

A full run of every source takes about 25 minutes, mostly reviews and SteamSpy; a normal
4-hourly call (Twitch, Kick, IGDB, Steam players) takes about 5 minutes.

### One source at a time

`--source NAME` runs one source now, due or not, records it in `runs`, and prints its top-10
tables. `--max-pages` and `--max-apps` (below) make a test run: it is **not** recorded in
`runs`, so a short test does not delay the next real run.

### Twitch

```powershell
uv run python -m radar.collect --source twitch
```

Two measurements are taken and the top 10 games of each are printed, read back from the database:

- **All languages:** the 100 most watched categories (`/helix/games/top`); for each one the
  viewers and channels of its live streams are added up (`/helix/streams?game_id=...`). Stream
  lists are read in pages of 100, at most `max_stream_pages_per_game` pages per game, so for big
  games the totals are a lower bound. `--max-pages N` overrides that limit for one run, e.g.
  `--max-pages 2` for a quick test.
- **Turkish:** every live Turkish stream is read (`/helix/streams?language=tr`, about 400 streams
  or 5 requests) and grouped by category. This also finds games that are popular in Turkey but
  not in the global top list. Their names and IGDB ids come from `/helix/games`.
  `max_pages_per_language_scan` is only a safety limit.

In `twitch_snapshots`, `pages_fetched` counts pages that held streams: per game for `all`, for the
whole scan for `tr`. Categories such as Just Chatting are stored but marked `is_game = 0` (list
in `config.toml`). A run with `--max-pages 2` takes under two minutes and stays well inside
Twitch's rate limit.

### Kick

```powershell
uv run python -m radar.collect --source kick
```

Every live Turkish stream is read from Kick's public API v2 (`/public/v2/livestreams?language_code=tr`,
up to 1000 streams per request, following `next_cursor`) and grouped by category. About 2,300
streams today, so a run needs 3–4 requests and a few seconds. It prints the top 10 games, read
back from the database.

- Kick publishes no rate limit; requests are kept at least `request_interval_seconds` apart.
- `max_pages` in `config.toml` is a safety limit. If it is ever reached, the rows are marked
  `channels_capped = 1`: the counts are then lower bounds.
- Kick categories are stored in `games` with their `kick_category_id`; the next step links them
  to Twitch games.

### Linking games (IGDB)

```powershell
uv run python -m radar.collect --source igdb
```

Links the same game across sources, so that each row of `games` can carry a Twitch id, a Kick
category id and a Steam app id. It changes only the `games` table, in one transaction, and a
second run changes nothing.

1. **Kick → Twitch, by name.** Names are compared without case, accents, punctuation or spaces
   (the Turkish `ı` counts as `i`), so "Metin 2" matches "Metin2". Candidates are the Twitch games
   already in the database; for games not there, Twitch is asked by exact title
   (`/helix/games?name=`) and then by search (`/helix/search/categories`). A search result is
   used only if its normalized title is equal and unique. Differences that no rule can see go
   into `[manual_matches]` in `config.toml`; Kick games still unmatched are written to the log.
   A matched Kick row is merged into the Twitch row; snapshots keep their platform ids.
2. **IGDB → Steam.** For games with an IGDB id, the Steam app id is read from IGDB's external
   games (`POST https://api.igdb.com/v4/external_games`, source Steam). IGDB uses the Twitch
   credentials. If a game lists several Steam apps, demos, betas and tests are skipped and the
   lowest remaining app id is taken.
3. **Manual Steam app ids.** `[steam_appid_overrides]` in `config.toml` covers games whose IGDB
   entry has no Steam link (or a wrong one); it wins over IGDB.

The run also refreshes `is_game` from the non-game list in `config.toml`, and prints how many
games have a Steam app id, how many are on IGDB but not on Steam (e.g. Fortnite, VALORANT), and
the most watched games in each group.

Kick sometimes has two categories for one game (e.g. "Minecraft" and "Minecraft: Java Edition").
A game row holds one Kick category, so the second one stays a separate row; its measurements are
still stored.

### Steam players

```powershell
uv run python -m radar.collect --source steam
```

Reads the current player count of every game that has a Steam app id
(`ISteamUserStats/GetNumberOfCurrentPlayers`, no key needed), one request per app, and prints
the top 10. About 270 apps today; with `players_request_interval_seconds` (0.2 s) between
requests a run takes under two minutes.

- `[steam_extra_apps]` in `config.toml` adds more apps of the same game (GTA V has a Legacy and
  an Enhanced app). Each app gets its own rows in `steam_snapshots`.
- Steam gives no count for some apps, mostly games that are not released yet. They are skipped
  and logged.
- Other errors (after retries) stop the run and nothing is written, so a snapshot is never
  half full.

### Steam reviews

```powershell
uv run python -m radar.collect --source reviews
uv run python -m radar.collect --source reviews --max-apps 15   # quick test
```

Stores new reviews of the same Steam apps, once per language in `review_languages`
(`all` and `turkish`), from `IUserReviewsService/GetAppReviews` (newest first, reviews of every
buyer, 100 per request; the older `appreviews` endpoint is deprecated). No key is needed.

- A pass stops at the first review stored by an earlier run, or after
  `reviews_per_game_per_day` new reviews (100). So the first run takes the newest 100 per game
  and language, and later runs only what was written since.
- "Earlier run" matters: the Turkish pass does not stop at a Turkish review that the `all` pass
  found a moment before. A review found by both passes is stored once (`recommendationid` is
  the primary key), so running twice in a row stores nothing new.
- Requests are kept `reviews_request_interval_seconds` (1 s) apart. A full run with about 270
  apps takes roughly 10–12 minutes. Any error (after retries) stops the run and nothing is
  written.
- Review texts are stored only in the local database and never committed.

### SteamSpy

```powershell
uv run python -m radar.collect --source steamspy
```

Stores SteamSpy's estimates for the same Steam apps (`api.php?request=appdetails`, no key): the
owners range (e.g. "1,000,000 .. 2,000,000"), the current US price in cents and the user tags
with their votes (JSON, most votes first). It prints the top 10 games by estimated owners.

- SteamSpy allows one request per second and refreshes its data once a day; the run is meant
  to be weekly. With about 270 apps it takes several minutes.
- Rows are keyed by UTC date: a second run on the same day replaces that day's rows.
- Apps SteamSpy does not know, and apps whose data the developer hid, are skipped and logged.

## Scheduling (Windows Task Scheduler)

`run_collect.bat` runs `uv run python -m radar.collect` from the project folder. It calls uv by
its full path (`%USERPROFILE%\.local\bin\uv.exe`, falling back to `uv` on the PATH), writes the
console output of the last call to `logs\last_run_console.txt` (for errors that happen before
logging starts) and passes the exit code on to Task Scheduler.

The task starts it **every hour**; `radar.collect` decides what is due, so a call with nothing
due ends in a few seconds. An hourly call keeps the 4-hour sources 3.5–4.5 hours apart even
after the computer was off: with a 4-hourly task, a run caught up at 09:00 would make the 12:00
call too early, leaving a 7-hour gap.

Create the task once, in PowerShell **started as administrator**. Replace the path, and the
user with `COMPUTERNAME\USERNAME` (see `whoami`):

```powershell
$action    = New-ScheduledTaskAction -Execute "C:\path\to\oyun-radar\run_collect.bat"
$trigger   = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Hours 1)
$principal = New-ScheduledTaskPrincipal -UserId "COMPUTERNAME\USERNAME" -LogonType S4U
$settings  = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "Oyun Radar" -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force
```

- The trigger repeats every hour from today's midnight, with no end.
- `S4U` runs the task as you, whether you are signed in or not, without storing a password
  and without opening a window. It has no network credentials, which it does not need: the
  APIs are public internet addresses.
- The settings: run as soon as possible after a missed start (the computer was off or asleep),
  run on battery and keep running when the power cable is pulled, stop after 2 hours, and
  never start a second copy while one is still running.
- Why not `schtasks /Create`: it has no switches for these settings, and a bare user name is
  ambiguous when the computer has the same name.

Check it:

```powershell
schtasks /Run /TN "Oyun Radar"                     # start it now
schtasks /Query /TN "Oyun Radar" /V /FO LIST       # "Last Result": 0 = ok, 1 = a source failed
```

The `runs` table and `logs/collect-YYYY-MM-DD.log` show what each call did. Remove the task
with `schtasks /Delete /TN "Oyun Radar" /F`.

## Tests

```powershell
uv run pytest
```

## License

[MIT](LICENSE)
