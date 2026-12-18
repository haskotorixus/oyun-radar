# Oyun Radar

A personal research tool that collects data from Twitch, Kick and Steam every day and stores it in a
local SQLite database. The long-term goal is a weekly report on which game genres are rising, what
players complain about, and where a solo developer could find a gap. There is a special focus on
Turkey (Turkish-language streams and Turkish Steam reviews), alongside the global picture.

> **Status:** Phase 1 (collector + SQLite), step 2 of 9: the Twitch collector works.
> Kick, IGDB, Steam and SteamSpy collectors follow.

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

## Tests

```powershell
uv run pytest
```

## License

[MIT](LICENSE)
