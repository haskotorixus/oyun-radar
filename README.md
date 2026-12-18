# Oyun Radar

A personal research tool that collects data from Twitch, Kick and Steam every day and stores it in a
local SQLite database. The long-term goal is a weekly report on which game genres are rising, what
players complain about, and where a solo developer could find a gap. There is a special focus on
Turkey (Turkish-language streams and Turkish Steam reviews), alongside the global picture.

> **Status:** Phase 1 (collector + SQLite), step 1 of 9: project skeleton and database schema.
> No data is collected yet.

## Only official APIs are used

All data comes from official, documented APIs. No website scraping and no private or internal
endpoints.

## Data sources

| Source | What is collected | How often |
|---|---|---|
| Twitch (Helix API) | Top games, viewers and channels per game (all languages and Turkish) | Every 4 hours |
| Kick (public API) | Top Turkish live categories, viewers and channels | Every 4 hours |
| IGDB | Mapping from Twitch games to Steam app IDs | With Twitch |
| Steam Web API | Current player counts | Every 4 hours |
| Steam store reviews | New reviews (all languages and Turkish) | Daily |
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

## Tests

```powershell
uv run pytest
```

## License

[MIT](LICENSE)
