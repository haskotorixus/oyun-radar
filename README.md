<p align="center">
  <img src="assets/banner.svg" alt="Oyun Radar: which games are rising on Twitch, Kick and Steam, with a focus on Turkey" width="100%">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.12-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/packaged_with-uv-DE5FE9?style=for-the-badge" alt="uv">
  <img src="https://img.shields.io/badge/storage-SQLite-003B57?style=for-the-badge&logo=sqlite&logoColor=white" alt="SQLite">
  <img src="https://img.shields.io/badge/runs_on-Windows_11-0078D4?style=for-the-badge" alt="Windows 11">
  <img src="https://img.shields.io/badge/license-MIT-22C55E?style=for-the-badge" alt="MIT license">
</p>
<p align="center">
  <img src="https://img.shields.io/badge/Twitch-Helix_API-9146FF?style=flat-square&logo=twitch&logoColor=white" alt="Twitch">
  <img src="https://img.shields.io/badge/Kick-public_API_v2-53FC18?style=flat-square&logo=kick&logoColor=black" alt="Kick">
  <img src="https://img.shields.io/badge/Steam-Web_API-1B2838?style=flat-square&logo=steam&logoColor=white" alt="Steam">
  <img src="https://img.shields.io/badge/IGDB-game_database-9147FF?style=flat-square" alt="IGDB">
  <img src="https://img.shields.io/badge/SteamSpy-estimates-F59E0B?style=flat-square" alt="SteamSpy">
  <img src="https://img.shields.io/badge/data-official_APIs_only-10B981?style=flat-square" alt="Official APIs only">
</p>

<p align="center">
  <b>A personal research tool that watches Twitch, Kick and Steam every few hours<br>
  and builds a local history of what people play, watch and say about games.</b>
</p>

<p align="center">
  <a href="#-what-it-collects">What it collects</a> •
  <a href="#-how-it-works">How it works</a> •
  <a href="#-quick-start">Quick start</a> •
  <a href="#-commands">Commands</a> •
  <a href="#-scheduling">Scheduling</a> •
  <a href="#-sources-in-detail">Sources in detail</a> •
  <a href="#%EF%B8%8F-roadmap">Roadmap</a>
</p>

---

## 🎯 Why

A weekly report that answers three questions:

| | Question |
|---|---|
| 📈 | Which game genres are **rising**? |
| 😤 | What do players **complain** about? |
| 🧩 | Where is a **gap** a solo developer could fill? |

There is a special focus on **Turkey** 🇹🇷 (Turkish-language streams and Turkish Steam reviews),
alongside the global picture.

> [!NOTE]
> **Status:** Phase 1 (collector + SQLite) and Phase 2 (analysis and the weekly report) are
> built: every source is collected and linked across platforms every hour, `radar trends` and
> `radar genres` show what is rising, and a Markdown report is written every Monday. The
> complaint analysis is ready but optional, as it uses a paid language model API.

## 📡 What it collects

| Source | What is collected | How often |
|---|---|---|
| 🟣 **Twitch** (Helix API) | Top 100 games with viewers and channels, all languages; **every** Turkish live stream, grouped by game | every 4 h |
| 🟢 **Kick** (public API v2) | **Every** Turkish live stream, grouped by category | every 4 h |
| 🔗 **IGDB** | Links Twitch games to Steam app ids; Kick categories are matched to Twitch games by name; genres, themes, game modes and player perspectives of each game | every 4 h (details weekly) |
| 🔵 **Steam** (Web API) | Current player count of every linked game | every 4 h |
| 💬 **Steam reviews** (Web API) | New reviews, all languages and Turkish, with vote and playtime | daily |
| 🟠 **SteamSpy** | Estimated owners, price and user tags | weekly |

> [!IMPORTANT]
> **Only official APIs are used.** All data comes from official, documented APIs: no website
> scraping and no private or internal endpoints. Collected data, including review texts, stays
> in the local database and is never committed to this repository.

## 🧭 How it works

```mermaid
flowchart LR
    TS(["⏰ Task Scheduler<br/>every hour"]) --> C{{"radar collect<br/>what is due?"}}
    C --> TW["Twitch"]
    C --> KI["Kick"]
    C --> IG["IGDB linking"]
    C --> SP["Steam players"]
    C --> RV["Steam reviews"]
    C --> SS["SteamSpy"]
    TW --> DB[("SQLite<br/>data/radar.db")]
    KI --> DB
    IG --> DB
    SP --> DB
    RV --> DB
    SS --> DB
    C -.-> LOG["runs table<br/>+ logs/"]
    C -- "Mondays" --> RP["Weekly report"]
    DB --> RP
    RP --> MD["reports/<br/>YYYY-Www.md"]

    classDef twitch fill:#9146FF,stroke:#9146FF,color:#fff
    classDef kick fill:#53FC18,stroke:#53FC18,color:#000
    classDef igdb fill:#EC4899,stroke:#EC4899,color:#fff
    classDef steam fill:#1B2838,stroke:#66C0F4,color:#fff
    classDef spy fill:#F59E0B,stroke:#F59E0B,color:#000
    classDef core fill:#0EA5E9,stroke:#0EA5E9,color:#fff
    classDef store fill:#10B981,stroke:#10B981,color:#fff
    class TW twitch
    class KI kick
    class IG igdb
    class SP,RV steam
    class SS spy
    class TS,C,RP core
    class DB,LOG,MD store
```

- Sources run in this order: Twitch → Kick → IGDB linking (so new Kick categories get linked) →
  Steam players (so newly found Steam apps are measured) → Steam reviews → SteamSpy. Last
  comes the [weekly report](#-weekly-report), once a week, read from the database.
- **Each source is independent.** If one fails (after up to 3 retries for 429 and 5xx), the
  error is logged and recorded, nothing of that source is written, and the next one still runs.
- **One transaction per source:** a source's data is saved completely or not at all.
- All times are stored in UTC as ISO 8601.

## 🚀 Quick start

**Requirements:** Windows 11 (other systems should work, but scheduling is set up for Windows
Task Scheduler), [uv](https://docs.astral.sh/uv/), which installs Python 3.12 if needed, and
[Git](https://git-scm.com/), which uv uses to fetch the code.

### Install as a command

```powershell
uv tool install git+https://github.com/haskotorixus/oyun-radar
radar setup             # folders, your keys (hidden typing), a key check, the database
radar collect --force   # every source now, about 25–30 minutes the first time
radar top               # what is watched and played right now
radar trends            # once there are two weeks of data: which games are rising
radar genres            # audience by genre: global, Turkish, Steam
```

`radar` is now on your PATH. Update it with `uv tool upgrade oyun-radar` and remove it with
`uv tool uninstall oyun-radar`; your data stays.

### Or work in a clone

```powershell
git clone https://github.com/haskotorixus/oyun-radar.git
cd oyun-radar
uv sync
uv run radar setup
uv run radar collect --force
```

In a clone, commands start with `uv run`. (`uv tool install --editable .` gives a `radar`
command that runs the clone.)

### Keys

`radar setup` asks for these and saves them in `.env`. Typing is hidden, Enter keeps a key that
is already set, and each pair is checked with one small request. You can also copy
`.env.example` to `.env` and fill it in.

| Variable | Where to get it |
|---|---|
| `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET` | Create an application in the [Twitch developer console](https://dev.twitch.tv/console). IGDB uses the same credentials. |
| `KICK_CLIENT_ID`, `KICK_CLIENT_SECRET` | Create an application in Kick's developer settings. |
| `LLM_MODEL`, `LLM_API_KEY` | Optional, only for [complaint analysis](#-complaint-analysis): the language model's id and an API key from the [provider's console](https://console.anthropic.com/settings/keys). Checked with a free model lookup that uses no tokens. |

Steam and SteamSpy need no keys.

> [!CAUTION]
> `.env` holds your secrets. `radar setup` never prints them, git ignores the file, and it must
> never be committed.

### Where things live

Settings (`config.toml`), keys (`.env`), the database (`data/radar.db`), logs (`logs/`) and
weekly reports (`reports/`) are kept in one **home folder**, the first of:

1. the folder in the `RADAR_HOME` environment variable;
2. the project folder, when `radar` runs from a clone;
3. `%LOCALAPPDATA%\OyunRadar`, for an installed command.

`radar status` shows which one is used. `radar setup` copies the default `config.toml` into a
new home folder; edit that copy to change limits, languages and name mappings.

## 🧰 Commands

| Command | What it does |
|---|---|
| `radar setup` | Creates the home folder and the database, asks for the keys and checks them. Safe to repeat. |
| `radar collect` | Runs every source that is **due**. This is what the scheduler calls. |
| `radar collect --force` | Runs every source now, due or not. |
| `radar collect --source NAME` | Runs one source now and prints its top-10 tables. `NAME` is `twitch`, `kick`, `igdb`, `steam`, `reviews` or `steamspy`. |
| `radar collect --source twitch --max-pages 2` | Quick Twitch test: 2 pages of streams per game. |
| `radar collect --source reviews --max-apps 15` | Quick review test: the first 15 Steam apps. |
| `radar status` | For each source: state, last success, when it runs next, last error. Also the database size, the newest report and the scheduled task's last result. Exit code 1 if a source has a problem. |
| `radar top [twitch\|kick\|steam] [--lang tr] [-n 20]` | Top games of the newest snapshots, read from the database (no API calls). |
| `radar trends [twitch\|kick\|steam] [--lang tr] [--days 7] [--falling] [-n 20]` | Biggest gains (or with `--falling`, losses) in average audience per game: the last 7 days against the 7 days before (no API calls). A snapshot a game is missing from counts as 0, except on Steam, where a game is measured only from the day it was first seen on a stream: there the average skips it, and a game measured in less than half of either period's snapshots is not compared. Games below `min_average` in `config.toml` are left out. Until both periods have snapshots, it shows the most watched games instead. |
| `radar genres [--by genre\|theme\|mode\|perspective\|tag] [--sort global\|local\|steam] [--rising] [--days 7]` | Average audience per genre (or IGDB theme, game mode, player perspective, or Steam tag): Twitch all languages, Twitch + Kick in Turkish, and Steam players, each with its share and its change against the 7 days before. A game counts in each of its genres; `--rising` orders by the largest gain in percent. Steam tags that say little about the kind of game (Multiplayer, Free to Play, ...) are left out; the list is in `config.toml` under `[genres]`. |
| `radar complaints [-n 10] [--game NAME]` | What players complain about, from the newest [complaint analysis](#-complaint-analysis): complaint categories across all games, then the top themes of each game with counts, the Turkish share and a quote (no API calls). |
| `radar complaints run [--dry-run] [--limit N]` | Sends the negative reviews of the last 7 days to the language model API as one batch, then waits up to 15 minutes (`--wait`) for the answers; run it again later to collect them. `--dry-run` shows what would be sent and the estimated cost, and sends nothing. |
| `radar report [--days 7]` | Writes a [report](#-weekly-report) of the last 7 days to `reports/YYYY-Www.md` in the home folder, named after this week (no API calls). The collector writes the whole week's report on its own after Monday 00:00. |
| `radar schedule on` / `off` | Registers or removes the hourly task (see [Scheduling](#-scheduling)). |
| `uv run pytest` | Runs the tests, in a clone (no network needed). |

In a clone, put `uv run` before each command. `uv run python -m radar.collect` with the same
options still works too.

> [!TIP]
> Test runs with `--max-pages` or `--max-apps` are **not** recorded in the `runs` table, so a
> short test never delays the next real run.

### When is a source due?

Each call looks at the `runs` table. A source is due when its last **successful** run started at
least its interval ago (`[schedule]` in `config.toml`: 4 hours for Twitch, Kick, IGDB and Steam
players, 24 hours for reviews, 7 days for SteamSpy), minus `grace_minutes` (30).

- The grace keeps a source from skipping a turn when the scheduler fires a little early, or when
  the source started late in the previous call because the sources before it took long.
- The weekly report has no interval and no grace: it is due from Monday 00:00 (local time) of
  the week after its last successful run, and covers the week that ended then.
- A source that is not due is recorded as `skipped`.
- A failed run does not count: a source whose scheduled run failed stays due and runs again at
  the next call.
- Every call writes one row per source to `runs` (start and end time, status `ok` / `error` /
  `skipped`, rows written, error message). A run that was killed halfway stays as `error` with
  "did not finish".
- Logs go to the console and to `logs/collect-YYYY-MM-DD.log`, with the full traceback of any
  error and a summary table at the end. The exit code is 1 if any source failed.

A full run of every source takes about 25–30 minutes, mostly reviews and SteamSpy; a normal
4-hourly call (Twitch, Kick, IGDB, Steam players) takes about 5 minutes.

## ⏰ Scheduling

In a terminal **started as administrator** (right-click PowerShell or Windows Terminal, "Run as
administrator"):

```powershell
radar schedule on    # in a clone: uv run radar schedule on, from the project folder
```

This registers the task "Oyun Radar", which starts `run_collect.bat` in the home folder every
hour:

- In a clone it is the repo's own file. It runs `uv run python -m radar.collect`, calling uv by
  its full path (`%USERPROFILE%\.local\bin\uv.exe`, falling back to `uv` on the PATH).
- For an installed command, `radar schedule on` writes one that runs `radar collect` with the
  installed Python.

Both write the console output of the last call to `logs\last_run_console.txt` (for errors that
happen before logging starts) and pass the exit code on to Task Scheduler. Without an
administrator terminal, `radar schedule on` changes nothing and prints the PowerShell below,
ready to paste into one.

The task starts it **every hour**, and `radar collect` decides what is due, so a call with
nothing due ends in a few seconds. An hourly call keeps the 4-hour sources 3.5–4.5 hours apart
even after the computer was off: with a 4-hourly task, a run caught up at 09:00 would make the
12:00 call too early, leaving a 7-hour gap.

```powershell
$action    = New-ScheduledTaskAction -Execute 'C:\path\to\home\run_collect.bat'
$trigger   = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Hours 1)
$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType S4U
$settings  = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'Oyun Radar' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force
```

| Setting | Why |
|---|---|
| Every hour, from today's midnight, no end | `radar collect` decides what actually runs. |
| `S4U` logon | Runs as you, signed in or not, without storing a password and without opening a window. It has no network credentials, which it does not need: the APIs are public internet addresses. |
| Start when available | A start missed while the computer was off or asleep runs as soon as possible. |
| Allow on battery, don't stop on battery | Laptops keep collecting when unplugged. |
| 2-hour limit, one copy at a time | A stuck run is stopped, and runs never overlap. |

`schtasks /Create` is not used: it has no switches for these settings, and a bare user name is
ambiguous when the computer has the same name.

Check it, start it, remove it:

```powershell
radar status                      # the task's state and last result, with every source
schtasks /Run /TN "Oyun Radar"    # start it now
radar schedule off                # remove the task (administrator terminal); data is kept
```

## 📚 Sources in detail

<details>
<summary><b>🟣 Twitch</b>: top games in all languages, every Turkish stream</summary>

<br>

```powershell
radar collect --source twitch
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

</details>

<details>
<summary><b>🟢 Kick</b>: every Turkish stream, grouped by category</summary>

<br>

```powershell
radar collect --source kick
```

Every live Turkish stream is read from Kick's public API v2 (`/public/v2/livestreams?language_code=tr`,
up to 1000 streams per request, following `next_cursor`) and grouped by category. About 2,000
streams, so a run needs 2–4 requests and a few seconds. It prints the top 10 games, read back
from the database.

- Kick publishes no rate limit; requests are kept at least `request_interval_seconds` apart.
- `max_pages` in `config.toml` is a safety limit. If it is ever reached, the rows are marked
  `channels_capped = 1`: the counts are then lower bounds.

</details>

<details>
<summary><b>🔗 Linking games (IGDB)</b>: one row per game across Twitch, Kick and Steam</summary>

<br>

```powershell
radar collect --source igdb
```

Links the same game across sources, so that each row of `games` can carry a Twitch id, a Kick
category id and a Steam app id, and reads each game's genres and the like from IGDB. Everything
is written in one transaction, and a second run changes nothing.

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
4. **Steam → IGDB.** Twitch gives no IGDB id for a few big games (Counter-Strike, Dota 2). Games
   with a Steam app id but no IGDB id get one from IGDB's external games, asked by Steam app id.
5. **Details.** Genres, themes, game modes, player perspectives and the first release date of
   every game with an IGDB id (`POST https://api.igdb.com/v4/games`, names expanded inline with
   `genres.name` etc.). New games get theirs in the next run; the rest are read again after
   `details_refresh_days` (`[igdb]` in `config.toml`, 7 days). About 550 games take 2 requests.

The run also refreshes `is_game` from the non-game list in `config.toml`, and prints how many
games have a Steam app id, how many are on IGDB but not on Steam (e.g. Fortnite, VALORANT), and
the most watched games in each group.

Kick sometimes has two categories for one game (e.g. "Minecraft" and "Minecraft: Java Edition").
A game row holds one Kick category, so the second one stays a separate row; its measurements are
still stored.

</details>

<details>
<summary><b>🔵 Steam players</b>: current player count of every linked game</summary>

<br>

```powershell
radar collect --source steam
```

Reads the current player count of every game that has a Steam app id
(`ISteamUserStats/GetNumberOfCurrentPlayers`, no key needed), one request per app, and prints
the top 10. With `players_request_interval_seconds` (0.2 s) between requests, a few hundred apps
take about two minutes.

- `[steam_extra_apps]` in `config.toml` adds more apps of the same game (GTA V has a Legacy and
  an Enhanced app). Each app gets its own rows in `steam_snapshots`.
- Steam gives no count for some apps, mostly games that are not released yet. They are skipped
  and logged.
- Other errors (after retries) stop the run and nothing is written, so a snapshot is never
  half full.

</details>

<details>
<summary><b>💬 Steam reviews</b>: new reviews, all languages and Turkish</summary>

<br>

```powershell
radar collect --source reviews
radar collect --source reviews --max-apps 15   # quick test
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
- Requests are kept `reviews_request_interval_seconds` (1 s) apart. A full run takes 10–20
  minutes. Any error (after retries) stops the run and nothing is written.
- Review texts are stored only in the local database and never committed.

</details>

<details>
<summary><b>🟠 SteamSpy</b>: owners range, price and tags</summary>

<br>

```powershell
radar collect --source steamspy
```

Stores SteamSpy's estimates for the same Steam apps (`api.php?request=appdetails`, no key): the
owners range (e.g. "1,000,000 .. 2,000,000"), the current US price in cents and the user tags
with their votes (JSON, most votes first). It prints the top 10 games by estimated owners.

- SteamSpy allows one request per second and refreshes its data once a day; the run is weekly
  and takes several minutes.
- Rows are keyed by UTC date: a second run on the same day replaces that day's rows.
- Apps SteamSpy does not know, and apps whose data the developer hid, are skipped and logged.

</details>

## 📰 Weekly report

Once a week the collector writes the report of the week that just ended (Monday 00:00 to
Monday 00:00, local time) to `reports/YYYY-Www.md` in the home folder, at its first call after
Monday midnight; if the computer was off, at the first call after it is back on. `radar status`
shows the newest report. `radar report` writes one by hand: the last 7 days up to now, under
this week's name, which the Monday run then replaces with the whole week. Either way it reads
only the database: no API call and no language model, every number and sentence comes from
code.

1. **Data.** How many snapshots and reviews the numbers stand on.
2. **Indie games.** Games with SteamSpy's Indie tag on their own: the small ones (at most a
   million estimated owners; `small_indie_max_owners` in `config.toml`), the ones gaining Steam
   players and Turkish viewers, the new releases, and the Steam tags they share. Estimated
   owners stand next to each game, because some big studios' games carry the tag too.
3. **Games.** Per source and language, the biggest gains and losses in average audience, as in
   `radar trends`. Until the 7 days before have snapshots, the biggest games instead.
4. **Genres.** IGDB genres by global viewers and Steam tags by Steam players, each with the
   Turkish viewers, shares and changes, and the genres and tags rising fastest.
5. **Steam reviews.** The games with the most negative reviews this week, in all languages and
   in Turkish; then the newest [complaint analysis](#-complaint-analysis), if there is one.
6. **Gap for a solo developer.** A hypothesis to check, not a finding: Steam tags whose players
   are spread over several games (the biggest holds at most half), where indie games hold a
   good share. Each comes with its change in players and viewers, its biggest game, the share
   of indie games and of recent releases, its negative reviews and, with a complaint analysis,
   its most common complaints. The conditions are in `config.toml` under `[report]`.

## 💬 Complaint analysis

`radar complaints run` reads the negative Steam reviews written in the last 7 days and asks a
language model what the players complain about. It is optional: everything else works without
it, and it sends nothing until its prices and a monthly budget are set in `config.toml`.

- **What is sent.** Games with at least 5 negative reviews of 20 characters or more. Per game
  the 60 newest, Turkish ones first (up to 30), each cut at 1,000 characters. One request per
  game, all in one batch: the batch API costs half the normal price and answers within 24
  hours, usually within one.
- **What the model does, and what it does not.** Per game it names up to 8 complaint themes,
  each with a category from a fixed list (servers, cheating, monetization, performance...), and
  lists the numbers of the reviews that make each complaint. It does not count anything: every
  count and share is worked out from those lists, and quotes are taken from the stored
  reviews.
- **Cost control.** `--dry-run` prints the plan and the estimated cost and sends nothing. A
  batch is sent only if this month's spending plus the estimate stays within
  `monthly_budget_usd`, and at most every 6 days (`--force` skips the wait, not the budget).
  Estimates learn from the token counts of earlier runs. The model id lives only in `.env`;
  its prices, the budget and the limits above are in `config.toml` under `[complaints]`.

> [!NOTE]
> The language model API is billed per token. Nothing is sent while `monthly_budget_usd` is 0,
> the default. A spend limit on the API workspace is a good second safety net.

## 🗄️ Database

Everything lives in one SQLite file, `data/radar.db` in the home folder.

| Table | One row per |
|---|---|
| `games` | game or category: name, Twitch id, Kick category id, IGDB id, Steam app id, `is_game`, first seen |
| `twitch_snapshots` | game per measurement and language (`all` / `tr`): viewers, channels, rank, pages read |
| `kick_snapshots` | category per measurement: viewers, channels, rank, `channels_capped` |
| `steam_snapshots` | Steam app per measurement: current players |
| `steamspy` | Steam app per day: owners range, price, tags (JSON) |
| `igdb_games` | IGDB game: first release date, when IGDB was last asked |
| `igdb_traits` | IGDB game and genre, theme, game mode or player perspective |
| `reviews` | Steam review: time, language, thumbs up or down, playtime, text |
| `llm_batches` | batch sent to the language model API: period, requests, estimated and real cost |
| `complaint_requests` | game per batch: answer status, tokens used |
| `complaint_inputs` | review sent in a request, by its number in the prompt |
| `complaint_themes` | complaint theme of a game: category, label, one-sentence summary, example review |
| `complaint_theme_reviews` | review that makes a complaint |
| `runs` | source per call: start, end, status, rows written, error |

## 🛣️ Roadmap

**Phase 1: collector + SQLite**

- [x] Project scaffold, config and database schema
- [x] Twitch: all languages and every Turkish stream
- [x] Kick: every Turkish stream
- [x] Linking: Kick → Twitch by name, Twitch → Steam via IGDB
- [x] Steam current players
- [x] Steam reviews, no duplicates
- [x] SteamSpy owners, price and tags
- [x] One command for every due source, `runs` table and logs
- [x] Windows Task Scheduler
- [x] One `radar` command: setup, collect, status, top, schedule

**Phase 2: analysis and weekly report**

- [x] Rising and falling games: `radar trends`
- [x] Audience by genre, theme, game mode, perspective and Steam tag: `radar genres`
- [ ] What players complain about, from reviews
- [x] Gaps a solo developer could fill, as a hypothesis
- [x] Weekly report: `radar report`
- [x] The report on a schedule, shown in `radar status`

## 📄 License

[MIT](LICENSE)
