"""`radar report`: the weekly report, one Markdown file per week in the home folder.

The file is reports/YYYY-Www.md, named after the ISO week (local time) the period ends in. The
collector writes the report of each week that has ended at its first call after Monday 00:00
local time (collect.py); `radar report` by hand covers the last 7 days up to now, under this
week's name, and the Monday run later replaces it with the whole week. Every number and every
sentence comes from code and the database: no API is asked and no language model writes
anything.

1. Data: the snapshots and reviews behind the numbers.
2. Indie games: small ones, gains, new releases and tags of the indie games alone (indie.py).
3. Games: biggest gains and losses in average audience per source (trends.py).
4. Genres: audience per IGDB genre and per Steam tag (genres.py).
5. Steam reviews: the games with the most negative reviews, then the newest complaint
   analysis if there is one (`radar complaints`, optional).
6. Gap for a solo developer: a hypothesis to check, not a finding. Steam tags whose players
   are spread over several games and where indie games and recent releases hold a good share.
"""

import json
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

from radar import complaints, db, genres, indie, trends
from radar.config import home_path

DEFAULT_FOLDER = "reports"
ROWS = 10  # rows per table
LOSSES = 5
RISING = 5  # genres (tags) per column in "Rising fastest"
COMPLAINT_GAMES = 5
GAP_NOTES = 3  # gap candidates described in a sentence
GAP_COMPLAINTS = 2  # complaint categories named per tag
INDIE_TAG = indie.INDIE_TAG
SMALL_INDIE_ROWS = 20
INDIE_TAGS_SHOWN = 3  # tags named next to an indie game
INDIE_TAG_GAMES = 3  # indie games a tag needs to be listed
INDIE_MIN_VIEWERS = 10  # average local viewers a game needs in "gaining viewers"
# Used when config.toml has no [report] section (a copy made before it existed).
DEFAULT_SETTINGS = {
    "gap_min_games": 3,
    "gap_max_top_share": 0.5,
    "gap_min_indie_share": 0.2,
    "recent_years": 2,
    "small_indie_max_owners": 1_000_000,
}


def report_settings(config: dict[str, Any]) -> dict[str, Any]:
    return {**DEFAULT_SETTINGS, **config.get("report", {})}


def week_start(moment: datetime) -> datetime:
    """Monday 00:00, local time, of the ISO week `moment` falls in (as UTC)."""
    day = moment.astimezone().date()
    return datetime.combine(day - timedelta(days=day.weekday()), time()).astimezone(UTC)


def next_week_start(last_run: datetime) -> datetime:
    """When the scheduled report is due again: Monday 00:00 (local time) of the week after its
    last successful run."""
    return week_start(last_run + timedelta(days=7))


def report_week(end: datetime) -> str:
    """"2026-W51": the ISO week (local time) of the period's last moment. A period ending at
    Monday 00:00 belongs to the week before."""
    year, week, _ = (end - timedelta(seconds=1)).astimezone().isocalendar()
    return f"{year}-W{week:02d}"


def report_path(config: dict[str, Any], end: datetime) -> Path:
    """reports/YYYY-Www.md in the home folder, for the period ending at `end`."""
    return home_path(config["paths"].get("reports", DEFAULT_FOLDER)) / f"{report_week(end)}.md"


# --- Markdown ------------------------------------------------------------------------------


def cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def md_table(head: list[str], rows: list[list[str]], left: int = 1) -> list[str]:
    """A Markdown table: the first `left` columns aligned left, the others right."""
    align = [":---"] * left + ["---:"] * (len(head) - left)
    lines = [f"| {' | '.join(head)} |", f"|{'|'.join(align)}|"]
    lines += [f"| {' | '.join(cell(value) for value in row)} |" for row in rows]
    return [*lines, ""]


def number(value: float) -> str:
    return f"{round(value):,}"


def share(part: float, whole: float) -> str:
    return f"{part / whole:.0%}" if whole else "-"


def change(ratio: float | None) -> str:
    return "-" if ratio is None else f"{ratio:+.0%}"


# --- 1. Data -------------------------------------------------------------------------------


def review_totals(counts: dict[int, db.ReviewCount]) -> tuple[int, int, int, int]:
    """Reviews, negative, local reviews, local negative, summed over every app."""
    return (sum(c.reviews for c in counts.values()), sum(c.negative for c in counts.values()),
            sum(c.local_reviews for c in counts.values()),
            sum(c.local_negative for c in counts.values()))


def data_section(
    tables: list[trends.TrendTable],
    reviews_now: dict[int, db.ReviewCount],
    reviews_before: dict[int, db.ReviewCount],
    local: str,
    days: int,
) -> list[str]:
    span = trends.span(days)
    rows = [[trends.title(t.source, t.language), f"{t.snapshots:,}", f"{t.previous_snapshots:,}"]
            for t in tables]
    now, _, local_now, _ = review_totals(reviews_now)
    before, _, local_before, _ = review_totals(reviews_before)
    lines = ["## Data", "", *md_table(["Snapshots", f"Last {span}", f"The {span} before"], rows)]
    lines += [f"Steam reviews written: {now:,} in the last {span} ({local_now:,} "
              f"{local.capitalize()}), {before:,} in the {span} before ({local_before:,}).", ""]
    if any(t.snapshots and not t.previous_snapshots for t in tables):
        lines += [f"Some measures have no snapshots in the {span} before yet: their changes "
                  "show as \"-\", and their game tables list the biggest games instead of the "
                  "biggest gains.", ""]
    return lines


# --- 2. Indie games ------------------------------------------------------------------------


def owners(text: str) -> str:
    """"2,000,000 .. 5,000,000" as "2M-5M"."""
    def short(value: str) -> str:
        count = int(value.replace(",", ""))
        for size, letter in ((1_000_000, "M"), (1_000, "K")):
            if count >= size:
                return f"{count / size:g}{letter}"
        return str(count)

    try:
        return "-".join(short(part) for part in text.split(" .. "))
    except ValueError:  # SteamSpy sent nothing, or another format
        return "-"


def before_and_change(now: float, before: float | None) -> list[str]:
    """The cells Before, Change and %."""
    if before is None:
        return ["-", "-", "-"]
    return [number(before), f"{round(now - before):+,}",
            change(now / before - 1) if before else "new"]


def indie_table(head: list[str], rows: list[list[str]], left: int) -> list[str]:
    """A ranked table, or "None."."""
    if not rows:
        return ["None.", ""]
    return md_table(["#", *head], [[str(i), *row] for i, row in enumerate(rows, 1)], left)


def indie_section(
    report: indie.IndieReport, days: int, floor: float, local: str, since: str, max_owners: int
) -> list[str]:
    span = trends.span(days)
    viewers = f"{local.upper()} viewers"
    lines = [
        "## Indie games", "",
        f"{len(report.games)} indie games had Steam players or {viewers} in the last {span}; "
        f"{report.steam_games:,} Steam games of any kind had players. Indie = the game has the "
        "Indie tag on SteamSpy, which some big studios' games have too: the owners (SteamSpy's "
        "estimate) tell them apart. Only games seen on Twitch or Kick are known, so an indie "
        "game nobody streams is missing.", "",
    ]
    if not report.games:
        return lines

    def about(game: indie.IndieGame) -> list[str]:
        return [game.name, ", ".join(game.tags[:INDIE_TAGS_SHOWN]) or "-"]

    lines += ["### Small indie games", "",
              f"At most {max_owners:,} owners, most Steam players first. The estimate can lag "
              "behind for a new game, so a sudden hit may still be listed as small.", ""]
    lines += indie_table(
        ["Game", "Tags", "Released", "Owners", "Players", "Before", "Change", "%", viewers],
        [[*about(g), g.released or "-", owners(g.owners), number(g.players),
          *before_and_change(g.players, g.players_before), number(g.viewers)]
         for g in indie.small_games(report, max_owners, SMALL_INDIE_ROWS)],
        left=4)

    if report.steam_comparable:
        lines += ["### Indie games gaining Steam players", "",
                  f"Games with at least {number(floor)} players now:", ""]
        rows = indie.player_gains(report, floor, ROWS)
    else:
        lines += ["### Indie games with the most Steam players", "",
                  "Nothing to compare the players with yet.", ""]
        rows = [game for game in report.games if game.players > 0][:ROWS]
    lines += indie_table(
        ["Game", "Tags", "Owners", "Players", "Before", "Change", "%", viewers],
        [[*about(g), owners(g.owners), number(g.players),
          *before_and_change(g.players, g.players_before), number(g.viewers)] for g in rows],
        left=3)

    if report.viewers_comparable:
        lines += [f"### Indie games gaining {viewers}", "",
                  f"Twitch and Kick together, games with at least {INDIE_MIN_VIEWERS} viewers "
                  "now:", ""]
        rows = indie.viewer_gains(report, INDIE_MIN_VIEWERS, ROWS)
    else:
        lines += [f"### Indie games with the most {viewers}", "",
                  "Twitch and Kick together. Nothing to compare the viewers with yet.", ""]
        rows = sorted((game for game in report.games if game.viewers > 0),
                      key=lambda game: (-game.viewers, game.name))[:ROWS]
    lines += indie_table(
        ["Game", "Tags", "Owners", viewers, "Before", "Change", "%", "Players"],
        [[*about(g), owners(g.owners), number(g.viewers),
          *before_and_change(g.viewers, g.viewers_before), number(g.players)] for g in rows],
        left=3)

    lines += ["### New indie games", "",
              f"First released since {since}, most Steam players first. IGDB gives some games "
              "the date they left Early Access, so a few are older than they look.", ""]
    lines += indie_table(
        ["Game", "Tags", "Released", "Owners", "Players", "%", viewers],
        [[*about(g), g.released or "-", owners(g.owners), number(g.players),
          before_and_change(g.players, g.players_before)[2], number(g.viewers)]
         for g in indie.new_games(report, since, ROWS)],
        left=4)

    tags = indie.by_tag(report, INDIE_TAG_GAMES)
    lines += ["### Steam tags among indie games", "",
              f"Tags of at least {INDIE_TAG_GAMES} indie games, counting indie games only. The "
              "change covers only the games that can be compared.", ""]
    lines += indie_table(
        ["Tag", "Games", "Players", "Change", viewers, "Biggest game"],
        [[tag.name, str(len(tag.games)), number(tag.players), change(tag.change_ratio()),
          number(tag.viewers),
          f"{tag.biggest().name} ({share(tag.biggest().players, tag.players)})"]
         for tag in tags[:ROWS]],
        left=2)
    rising = indie.rising_tags(tags, INDIE_TAG_GAMES, floor, RISING)
    if rising:
        lines += ["Rising fastest: " + ", ".join(
            f"{tag.name} {change(tag.change_ratio())}" for tag in rising) + ".", ""]
    return lines


# --- 3. Games ------------------------------------------------------------------------------


def trend_rows(games: list[trends.GameTrend]) -> list[list[str]]:
    rows = []
    for rank, game in enumerate(games, start=1):
        if game.previous is None:
            before = diff = ratio = "-"
        else:
            before, diff = number(game.previous), f"{round(game.change):+,}"
            ratio = change(game.change_ratio) if game.change_ratio is not None else "new"
        average = number(game.average) + ("+" if game.capped else "")
        rows.append([str(rank), game.name, average, before, diff, ratio])
    return rows


def games_section(tables: list[trends.TrendTable], days: int, floor: float) -> list[str]:
    span = trends.span(days)
    lines = ["## Games", ""]
    for table in tables:
        unit = "Players" if table.source == "steam" else "Viewers"
        lines += [f"### {trends.title(table.source, table.language)}", ""]
        if not table.snapshots:
            lines += [f"No snapshots in the last {span}.", ""]
            continue
        if not table.comparable:
            lines += ["Nothing to compare with yet. The biggest games, average per snapshot:", ""]
            biggest = trends.most_watched(table, ROWS)
            lines += md_table(["#", "Game", unit], [
                [str(rank), game.name, number(game.average) + ("+" if game.capped else "")]
                for rank, game in enumerate(biggest, start=1)
            ], left=2)
            continue
        head = ["#", "Game", unit, "Before", "Change", "%"]
        gains = trends.biggest_changes(table, floor, ROWS)
        losses = trends.biggest_changes(table, floor, LOSSES, falling=True)
        lines += [f"Biggest gains in average {unit.lower()} per snapshot (games averaging at "
                  f"least {number(floor)} in one of the two periods):", ""]
        lines += md_table(head, trend_rows(gains), left=2) if gains else ["None.", ""]
        lines += ["Biggest losses:", ""]
        lines += md_table(head, trend_rows(losses), left=2) if losses else ["None.", ""]
        if skipped := trends.not_compared(table, floor):
            lines += [trends.not_compared_note(skipped), ""]
    return lines


# --- 4. Genres -----------------------------------------------------------------------------


def audience_cells(report: genres.GenreReport, row: genres.TraitRow, column: str) -> list[str]:
    audience = row.audience[column]
    if not report.comparable[column]:
        ratio = "-"
    elif audience.change_ratio() is not None:
        ratio = change(audience.change_ratio())
    else:
        ratio = "new" if audience.is_new() else "-"
    return [number(audience.average), share(audience.average, report.totals[column].average),
            ratio]


def genre_table(report: genres.GenreReport, sort: str, floor: float) -> list[str]:
    local = report.local_language
    title = genres.column_title(sort, local)
    lines = [f"### {genres.KIND_TITLES[report.kind]}, by {title}", ""]
    head = ["Genre" if report.kind == "genre" else "Tag", "Games"]
    for column in genres.COLUMNS:
        head += [genres.column_title(column, local), "Share", "Change"]
    rows = genres.ordered(report, sort, rising=False, min_average=floor, limit=ROWS)
    lines += md_table(head, [
        [row.name, str(len(row.games))]
        + [value for column in genres.COLUMNS for value in audience_cells(report, row, column)]
        for row in rows
    ])
    rising = []
    for column in genres.COLUMNS:
        if not report.comparable[column]:
            continue
        top = [row for row in genres.ordered(report, column, True, floor, RISING)
               if row.audience[column].change_ratio() > 0]
        if top:
            rising.append(f"- {genres.column_title(column, local)}: " + ", ".join(
                f"{row.name} {change(row.audience[column].change_ratio())}" for row in top))
    if rising:
        lines += [f"Rising fastest, in percent (at least {number(floor)} in one of the two "
                  "periods):", "", *rising, ""]
    return lines


# --- 5. Steam reviews ----------------------------------------------------------------------


def reviews_section(
    counts: dict[int, db.ReviewCount], names: dict[int, str], local: str
) -> list[str]:
    label = local.capitalize()
    total, negative, local_total, local_negative = review_totals(counts)
    lines = ["## Steam reviews", ""]
    if not total:
        return [*lines, "No reviews written in this period are stored.", ""]
    lines += [f"{total:,} reviews written in this period are stored, {share(negative, total)} "
              f"of them negative; {local_total:,} in {label}, {share(local_negative, local_total)}"
              " negative.", ""]
    angriest = sorted((item for item in counts.items() if item[1].negative),
                      key=lambda item: (-item[1].negative, item[0]))[:ROWS]
    if angriest:
        lines += ["Most negative reviews:", ""]
        lines += md_table(
            ["#", "Game", "Reviews", "Negative", "Share", label, f"{label} negative", "Share"],
            [[str(rank), names.get(appid, f"Steam app {appid}"), f"{c.reviews:,}",
              f"{c.negative:,}", share(c.negative, c.reviews), f"{c.local_reviews:,}",
              f"{c.local_negative:,}", share(c.local_negative, c.local_reviews)]
             for rank, (appid, c) in enumerate(angriest, start=1)],
            left=2,
        )
    return lines


def complaint_section(
    conn: sqlite3.Connection,
    batch: db.LlmBatchRow | None,
    names: dict[int, str],
    local: str,
    current: trends.Period,
) -> list[str]:
    lines = ["### Complaint analysis", ""]
    if batch is None:
        return [*lines, "None yet. The complaint analysis is optional and paid per use; "
                "`radar complaints run --dry-run` shows what it would send and cost.", ""]
    label = local.capitalize()
    period = trends.Period(datetime.fromisoformat(batch.period_start),
                           datetime.fromisoformat(batch.period_end))
    answered = [g for g in db.analysed_games(conn, batch.batch_id, local) if g.status == "ok"]
    total = sum(g.reviews for g in answered)
    local_total = sum(g.local_reviews for g in answered)
    lines.append(f"From the newest analysis: negative reviews written {period.local()} (local "
                 f"time), {len(answered)} games, {total:,} reviews ({local_total:,} {label}).")
    if period.end <= current.start:
        lines.append("It covers an earlier period than this report.")
    lines.append("")
    categories = db.category_counts(conn, batch.batch_id, local)[:ROWS]
    lines += md_table(["Category", "Games", "Reviews", "Share", label, "Share"], [
        [c.category, str(c.games), f"{c.reviews:,}", share(c.reviews, total),
         f"{c.local_reviews:,}", share(c.local_reviews, local_total)]
        for c in categories
    ])
    themes: dict[int, list[db.ThemeCount]] = {}
    for theme in db.theme_counts(conn, batch.batch_id, local):
        themes.setdefault(theme.steam_appid, []).append(theme)
    for game in answered[:COMPLAINT_GAMES]:
        name = names.get(game.steam_appid, f"Steam app {game.steam_appid}")
        lines += [f"**{name}**: {game.reviews} reviews ({game.local_reviews} {label})", ""]
        for t in themes.get(game.steam_appid, [])[:complaints.THEMES_PER_GAME]:
            lines.append(f"- [{t.category}] {t.label}: {t.reviews} reviews "
                         f"({share(t.reviews, game.reviews)}), {label} {t.local_reviews}. "
                         f"{t.summary}".rstrip())
        lines.append("")
    return lines


# --- 6. Gap for a solo developer -----------------------------------------------------------


@dataclass
class TagGap:
    name: str
    players: float = 0.0  # sum of its games' average Steam players in the last D days
    previous: float = 0.0  # its compared games in the D days before
    games: list[tuple[float, str]] = field(default_factory=list)  # (players, name), playing now
    indie: float = 0.0  # players of its games tagged Indie
    recent: float = 0.0  # players of its games first released since the "recent" date
    reviews: int = 0  # reviews of its games written in the last D days
    negative: int = 0
    complaints: dict[str, int] = field(default_factory=dict)  # category -> reviews
    compared: float = 0.0  # the part of `players` from games that have a "before"

    def biggest(self) -> tuple[float, str]:
        return max(self.games) if self.games else (0.0, "")

    def top_share(self) -> float:
        return self.biggest()[0] / self.players if self.players else 1.0

    def indie_share(self) -> float:
        return self.indie / self.players if self.players else 0.0

    def change_ratio(self) -> float | None:
        return self.compared / self.previous - 1 if self.previous else None


def complaint_reviews(
    conn: sqlite3.Connection, batch: db.LlmBatchRow | None, local: str
) -> dict[int, dict[str, int]]:
    """Steam app -> complaint category -> reviews, from the newest complaint analysis."""
    result: dict[int, dict[str, int]] = {}
    if batch is not None:
        for theme in db.theme_counts(conn, batch.batch_id, local):
            per_app = result.setdefault(theme.steam_appid, {})
            per_app[theme.category] = per_app.get(theme.category, 0) + theme.reviews
    return result


def tag_gaps(
    conn: sqlite3.Connection,
    steam: trends.TrendTable,
    reviews: dict[int, db.ReviewCount],
    complained: dict[int, dict[str, int]],
    recent_since: str,
    ignore: Collection[str] = (),
) -> list[TagGap]:
    """Steam players, indie and recent shares, reviews and complaints per Steam tag (the top
    SteamSpy tags of each game, as in `radar genres --by tag`, without the `ignore`d ones)."""
    tags = db.latest_steam_tags(conn)
    igdb_of: dict[int, int] = {}
    for game in db.all_games(conn):
        if game.steam_appid is not None and game.igdb_id is not None:
            igdb_of.setdefault(game.steam_appid, game.igdb_id)
    released = db.igdb_first_releases(conn)
    gaps: dict[str, TagGap] = {}
    for game in steam.games:
        appid = int(game.key)
        text = tags.get(appid, "")
        votes = json.loads(text) if text else {}
        indie = isinstance(votes, dict) and INDIE_TAG in votes
        release = released.get(igdb_of.get(appid, 0))
        recent = release is not None and release >= recent_since
        count = reviews.get(appid)
        for name in genres.top_tags(text, ignore=ignore):
            if name == INDIE_TAG:
                continue
            gap = gaps.setdefault(name, TagGap(name))
            if game.previous is not None:
                gap.compared += game.average
                gap.previous += game.previous
            if game.average > 0:
                gap.players += game.average
                gap.games.append((game.average, game.name))
                gap.indie += game.average if indie else 0.0
                gap.recent += game.average if recent else 0.0
            if count:
                gap.reviews += count.reviews
                gap.negative += count.negative
            for category, n in complained.get(appid, {}).items():
                gap.complaints[category] = gap.complaints.get(category, 0) + n
    return list(gaps.values())


def gap_candidates(
    gaps: list[TagGap], settings: dict[str, Any], floor: float, comparable: bool
) -> list[TagGap]:
    """Tags that pass every condition: fastest growing first or, until there is a period to
    compare with, the most players in indie games first."""
    chosen = [
        gap for gap in gaps
        if len(gap.games) >= settings["gap_min_games"] and gap.players >= floor
        and gap.top_share() <= settings["gap_max_top_share"]
        and gap.indie_share() >= settings["gap_min_indie_share"]
    ]
    if comparable:
        return sorted(chosen, key=lambda gap: (gap.change_ratio() is None,
                                               -(gap.change_ratio() or 0.0), gap.name))
    return sorted(chosen, key=lambda gap: (-gap.indie, gap.name))


def top_complaints(gap: TagGap) -> list[str]:
    ranked = sorted(gap.complaints.items(), key=lambda item: (-item[1], item[0]))
    return [category for category, _ in ranked[:GAP_COMPLAINTS]]


def viewer_change(report: genres.GenreReport, name: str, column: str) -> str:
    row = next((row for row in report.rows if row.name == name), None)
    if row is None or not report.comparable[column]:
        return "-"
    return change(row.audience[column].change_ratio())


def gap_note(gap: TagGap, since: str) -> str:
    players, name = gap.biggest()
    note = (f"- **{gap.name}**: {len(gap.games)} games share {number(gap.players)} Steam "
            f"players; the biggest, {name}, has {share(players, gap.players)}. Indie games "
            f"hold {share(gap.indie, gap.players)}, games first released since {since} hold "
            f"{share(gap.recent, gap.players)}.")
    if gap.reviews:
        note += (f" {share(gap.negative, gap.reviews)} of its {gap.reviews:,} reviews in this "
                 "period were negative")
        named = top_complaints(gap)
        note += f"; the most common complaints: {', '.join(named)}." if named else "."
    return note


def gap_section(
    gaps: list[TagGap],
    tag_report: genres.GenreReport,
    settings: dict[str, Any],
    floor: float,
    steam_comparable: bool,
    since: str,
) -> list[str]:
    local = tag_report.local_language
    lines = [
        "## Gap for a solo developer (hypothesis)", "",
        "A hypothesis to check, not a finding. Steam tags where the players are spread over "
        "several games, and where indie games and recent releases hold a good share: signs "
        "that a small team can get noticed. Measured in Steam current players (average per "
        f"snapshot). A tag is listed if at least {settings['gap_min_games']} of its games have "
        f"players, together at least {number(floor)}, its biggest game holds at most "
        f"{settings['gap_max_top_share']:.0%} of them and indie games at least "
        f"{settings['gap_min_indie_share']:.0%}. Indie = the game has the Indie tag on "
        f"SteamSpy; recent = first released (IGDB) since {since}.", "",
        "Order: the largest gain in players first; until there is a period to compare with, "
        "the most players in indie games first.", "",
    ]
    chosen = gap_candidates(gaps, settings, floor, steam_comparable)
    if not chosen:
        return [*lines, "No Steam tag meets every condition in this period.", ""]
    with_complaints = any(gap.complaints for gap in chosen)
    head = ["Tag", "Games", "Players", "Change", "Global viewers change",
            f"{local.upper()} viewers change", "Biggest game", "Indie", "Recent",
            "Negative reviews"]
    head += ["Complaints"] if with_complaints else []
    rows = []
    for gap in chosen[:ROWS]:
        players, name = gap.biggest()
        row = [gap.name, str(len(gap.games)), number(gap.players),
               change(gap.change_ratio()) if steam_comparable else "-",
               viewer_change(tag_report, gap.name, "global"),
               viewer_change(tag_report, gap.name, "local"),
               f"{name} ({share(players, gap.players)})", share(gap.indie, gap.players),
               share(gap.recent, gap.players), share(gap.negative, gap.reviews)]
        row += [", ".join(top_complaints(gap)) or "-"] if with_complaints else []
        rows.append(row)
    lines += md_table(head, rows)
    lines += [gap_note(gap, since) for gap in chosen[:GAP_NOTES]]
    return [*lines, ""]


# --- The whole report ----------------------------------------------------------------------


def notes_section(
    days: int, local_language: str, review_language: str, ignored: Collection[str]
) -> list[str]:
    span = trends.span(days)
    label = review_language.capitalize()
    lines = [
        "## How to read this report", "",
        f"- Averages are per snapshot over the last {span}; a snapshot without the game counts "
        "as 0 (on Twitch all languages: it was below the top list; Steam: see below). \"+\" after a number: a "
        "page limit was reached, so the real count may be higher.",
        "- Steam is measured per game, from the day the game was first seen on a stream: its "
        "averages cover only the snapshots that measured the game. A game measured in less than "
        "half of the snapshots of either period is not compared, and the changes of genres and "
        "tags leave it out.",
        f"- Global = Twitch, all languages (games in its top list). {local_language.upper()} = "
        f"Twitch and Kick, every live stream in that language.",
        "- A game counts in each of its genres and tags, so shares add up to more than 100%.",
    ]
    if ignored:
        lines.append(f"- Steam tags that say little about the kind of game are left out "
                     f"(config.toml [genres]): {', '.join(ignored)}.")
    return [
        *lines,
        "- Steam reviews are stored up to a daily limit per game and language (config.toml "
        "[steam]), newest first: for the busiest games the counts are samples, and a period "
        "with fewer stored reviews did not necessarily have fewer reviews.",
        f"- {label} reviews are read in a pass of their own, with a limit of their own, so for "
        f"the busiest games they make up more of the stored reviews than of all reviews: "
        f"compare the {label} negative share with the overall one, not the {label} count with "
        "the total.",
        "",
    ]


@dataclass(frozen=True)
class Report:
    text: str
    end: datetime  # end of the period (UTC); names the file


def build_report(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    days: int = trends.DEFAULT_DAYS,
    now: datetime | None = None,
) -> Report | None:
    """The report, or None if the last `days` days have no snapshots at all."""
    current, previous = trends.last_periods(days, now)
    tables = [trends.load_table(conn, config, source, language, current, previous)
              for source, language in trends.measures(config, trends.SOURCES, None)]
    if not any(table.snapshots for table in tables):
        return None
    settings = report_settings(config)
    floor = trends.min_average(config)
    local = complaints.local_language(config)
    reviews_now = db.review_counts(conn, *current.bounds(), local)
    reviews_before = db.review_counts(conn, *previous.bounds(), local)
    names = db.steam_app_names(conn)
    batch = db.newest_batch(conn, "ended")
    genre_report = genres.gather(conn, config, "genre", days, now)
    tag_report = genres.gather(conn, config, "tag", days, now)
    steam = next(table for table in tables if table.source == "steam")
    since = (current.end - timedelta(days=round(365.25 * settings["recent_years"]))).date()
    gaps = tag_gaps(conn, steam, reviews_now, complaint_reviews(conn, batch, local),
                    since.isoformat(), tag_report.ignored)

    span = trends.span(days)
    lines = [
        f"# Oyun Radar: week {report_week(current.end)}", "",
        f"Last {span}: {current.local()} (local time), compared with the {span} before "
        f"({previous.local()}). Written by `radar report`: every number is counted from the "
        "collected data; the gap section is a hypothesis, not a finding.", "",
    ]
    lines += data_section(tables, reviews_now, reviews_before, local, days)
    lines += indie_section(indie.gather(conn, config, tables), days, floor,
                           config["kick"]["language"], since.isoformat(),
                           settings["small_indie_max_owners"])
    lines += games_section(tables, days, floor)
    lines += ["## Genres", ""]
    lines += genre_table(genre_report, "global", floor) + genre_table(tag_report, "steam", floor)
    lines += reviews_section(reviews_now, names, local)
    lines += complaint_section(conn, batch, names, local, current)
    lines += gap_section(gaps, tag_report, settings, floor, steam.comparable, since.isoformat())
    lines += notes_section(days, config["kick"]["language"], local, tag_report.ignored)
    return Report("\n".join(lines).rstrip() + "\n", current.end)


def write_report(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    days: int = trends.DEFAULT_DAYS,
    now: datetime | None = None,
) -> Path | None:
    """Write the report of the `days` days up to `now` and return its path (None: the period
    has no snapshots, nothing was written)."""
    report = build_report(conn, config, days, now)
    if report is None:
        return None
    path = report_path(config, report.end)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report.text, encoding="utf-8")
    return path


def write_last_week(
    conn: sqlite3.Connection, config: dict[str, Any], now: datetime | None = None
) -> Path | None:
    """The scheduled report: the last whole week, Monday 00:00 to Monday 00:00 (local time)."""
    return write_report(conn, config, trends.DEFAULT_DAYS, week_start(now or datetime.now(UTC)))


def newest_report(folder: Path) -> Path | None:
    """The report file written last, or None."""
    files = [path for path in folder.glob("*.md") if path.is_file()] if folder.is_dir() else []
    return max(files, key=lambda path: path.stat().st_mtime, default=None)
