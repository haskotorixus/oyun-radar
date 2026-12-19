"""`radar complaints`: what players complain about, from negative Steam reviews.

`radar complaints run` does this:
1. Pick. Games with at least `min_negative_reviews` negative reviews written in the last
   `days` days. Per game the newest reviews are sent, reviews in the local language (the
   language in [steam] review_languages besides "all", i.e. Turkish) first.
2. Estimate. Tokens and cost, from the characters sent and what earlier runs used.
   `--dry-run` stops here: it sends nothing and costs nothing.
3. Send. One batch to the language model API (see llm.py), one request per game, but only
   if this month's spending plus the estimate stays within `monthly_budget_usd`.
4. Collect. Once the batch has ended (usually within an hour; run the command again to check),
   the themes are stored and shown.

The model only names complaint themes and lists, for each theme, the numbers of the reviews
that make that complaint. Every count and share is worked out here from those lists, and
quotes are taken from the stored reviews, never from the model's text.

`radar complaints` (or `radar complaints show`) prints the newest stored results.
"""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from radar import db, llm
from radar.config import MissingSecretError, require_env
from radar.http import make_client
from radar.trends import Period, last_periods

ACTIONS = ("show", "run")
DEFAULT_WAIT_MINUTES = 15
POLL_SECONDS = 30
SHOW_GAMES = 10
THEMES_PER_GAME = 3
MAX_THEMES = 8
QUOTE_CHARS = 160
# The batch API bills half the list price (input and output alike).
BATCH_PRICE_FACTOR = 0.5
# Guesses until a first run shows the real numbers (then those are used): characters per input
# token (lower than English's ~4, as reviews come in many languages) and output tokens per
# request (themes plus the model's own thinking).
CHARS_PER_TOKEN_GUESS = 2.5
OUTPUT_TOKENS_GUESS = 2000

CATEGORIES = {
    "performance": "frame rate, stutter, loading times, poor optimisation, hardware demands",
    "bugs": "bugs, crashes, glitches, broken saves or quests",
    "servers": "connection problems, lag, server downtime, queues, login trouble",
    "cheating": "cheaters, hackers, weak anti-cheat",
    "monetization": "microtransactions, battle passes, loot boxes, pay to win, paid DLC",
    "price": "too expensive for what it offers, regional pricing",
    "content": "too little content, repetitive, nothing left to do",
    "gameplay": "core mechanics, combat, game feel, design choices",
    "balance": "overpowered or useless weapons, characters or strategies",
    "progression": "grind, slow or unfair progression, poor rewards",
    "difficulty": "too hard, too easy, unfair difficulty spikes",
    "matchmaking": "unfair matches, long waits for a match, ranking",
    "community": "toxic players, bad teammates, griefing, too few players",
    "story": "writing, characters, ending",
    "interface": "menus, user interface, control setup, accessibility",
    "localization": "missing or poor translation, missing language support",
    "launcher_account": "launchers, account linking, DRM, kernel-level anti-cheat, sign-in",
    "developer": "updates that made it worse, poor communication, ignored feedback, "
                 "abandonment, broken promises",
    "other": "anything that fits none of the above",
}

SYSTEM_PROMPT = (
    "You read negative Steam reviews of one game for a market research tool and find what "
    "the reviewers complain about.\n\n"
    f"Group the complaints into themes, at most {MAX_THEMES}, the most common first. A theme is "
    "one concrete complaint that several reviewers share (\"servers drop players during "
    "matches\"), not a vague area (\"bad game\"). For each theme give:\n"
    "- category: the one category below that fits best.\n"
    "- label: a short name, at most 6 words.\n"
    "- summary: one sentence on what exactly the players are angry about.\n"
    "- reviews: the numbers of all reviews that make this complaint. A review can belong to "
    "several themes.\n"
    "- example: the number of the review, from that list, that states the complaint most "
    "clearly.\n\n"
    "Leave out reviews that make no concrete complaint (jokes, memes, single words) and "
    "complaints that only one review makes. Do not count or estimate anything; only list "
    "review numbers. The reviews can be in any language; write labels and summaries in "
    "English.\n\nCategories:\n"
    + "\n".join(f"- {name}: {description}" for name, description in CATEGORIES.items())
)

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "themes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": list(CATEGORIES)},
                    "label": {"type": "string"},
                    "summary": {"type": "string"},
                    "reviews": {"type": "array", "items": {"type": "integer"}},
                    "example": {"type": "integer"},
                },
                "required": ["category", "label", "summary", "reviews", "example"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["themes"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Settings:
    days: int
    min_negative_reviews: int
    max_reviews_per_game: int
    max_local_reviews_per_game: int
    min_review_chars: int
    max_review_chars: int
    max_output_tokens: int
    effort: str
    input_usd_per_million: float
    output_usd_per_million: float
    monthly_budget_usd: float
    min_days_between_runs: float


def settings(config: dict[str, Any]) -> Settings:
    c = config.get("complaints", {})
    return Settings(
        days=c.get("days", 7),
        min_negative_reviews=c.get("min_negative_reviews", 5),
        max_reviews_per_game=c.get("max_reviews_per_game", 60),
        max_local_reviews_per_game=c.get("max_local_reviews_per_game", 30),
        min_review_chars=c.get("min_review_chars", 20),
        max_review_chars=c.get("max_review_chars", 1000),
        max_output_tokens=c.get("max_output_tokens", 8000),
        effort=c.get("effort", "low"),
        input_usd_per_million=float(c.get("input_usd_per_million", 0)),
        output_usd_per_million=float(c.get("output_usd_per_million", 0)),
        monthly_budget_usd=float(c.get("monthly_budget_usd", 0)),
        min_days_between_runs=float(c.get("min_days_between_runs", 6)),
    )


def local_language(config: dict[str, Any]) -> str:
    """The Steam review language besides "all" (e.g. "turkish")."""
    others = [x for x in config["steam"]["review_languages"] if x != "all"]
    return others[0] if others else "turkish"


# --- 1. Pick -------------------------------------------------------------------------------


@dataclass(frozen=True)
class GameInput:
    steam_appid: int
    name: str
    reviews: list[db.NegativeReview]  # in prompt order: number 1 is reviews[0]
    local: int  # of them in the local language
    available: int  # negative reviews the game had in the period


@dataclass(frozen=True)
class Plan:
    period: Period
    games: list[GameInput]
    skipped_games: int  # games with too few negative reviews


def pick_reviews(
    reviews: list[db.NegativeReview], local: str, max_total: int, max_local: int
) -> list[db.NegativeReview]:
    """Up to `max_local` local-language reviews, the rest of `max_total` from other languages;
    when a side has too few, the other fills the room. Newest first in the result."""
    local_reviews = [r for r in reviews if r.language == local]
    other_reviews = [r for r in reviews if r.language != local]
    taken = local_reviews[:max_local]
    taken += other_reviews[:max_total - len(taken)]
    taken += local_reviews[max_local:max_local + max_total - len(taken)]
    return sorted(taken, key=lambda r: (r.created_at, r.recommendationid), reverse=True)


def make_plan(
    conn: Any, config: dict[str, Any], s: Settings, now: datetime | None = None,
    limit: int | None = None,
) -> Plan:
    period = last_periods(s.days, now)[0]
    start, end = period.bounds()
    by_app: dict[int, list[db.NegativeReview]] = {}
    for review in db.negative_reviews(conn, start, end, s.min_review_chars):
        by_app.setdefault(review.steam_appid, []).append(review)
    names = db.steam_app_names(conn)
    local = local_language(config)
    games, skipped = [], 0
    for appid, reviews in by_app.items():
        if len(reviews) < s.min_negative_reviews:
            skipped += 1
            continue
        chosen = pick_reviews(reviews, local, s.max_reviews_per_game,
                              s.max_local_reviews_per_game)
        games.append(GameInput(appid, names.get(appid, f"Steam app {appid}"), chosen,
                               sum(r.language == local for r in chosen), len(reviews)))
    games.sort(key=lambda g: (-len(g.reviews), -g.available, g.steam_appid))
    if limit is not None:
        games = games[:limit]
    return Plan(period, games, skipped)


# --- 2. Prompt and estimate ----------------------------------------------------------------


def one_line(text: str, max_chars: int) -> str:
    """Text on one line, cut at max_chars (with an ellipsis when cut)."""
    text = " ".join(text.split())
    return text if len(text) <= max_chars else text[:max_chars - 1].rstrip() + "…"


def user_prompt(game: GameInput, max_review_chars: int) -> str:
    lines = [
        f"Game: {game.name}",
        f"{len(game.reviews)} negative Steam reviews, newest first. Each starts with its "
        "number, its language and the reviewer's hours played when writing it.",
        "",
    ]
    for number, review in enumerate(game.reviews, start=1):
        hours = "?" if review.playtime_hours is None else f"{review.playtime_hours:g}"
        lines.append(f"[{number}] ({review.language}, {hours} h) "
                     f"{one_line(review.text, max_review_chars)}")
    return "\n".join(lines)


def request_params(model: str, s: Settings, prompt: str) -> dict[str, Any]:
    """The Messages API body of one game's request."""
    output_config: dict[str, Any] = {"format": {"type": "json_schema", "schema": ANSWER_SCHEMA}}
    if s.effort:
        output_config["effort"] = s.effort
    return {
        "model": model,
        "max_tokens": s.max_output_tokens,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": prompt}],
        "output_config": output_config,
    }


SCHEMA_CHARS = len(json.dumps(ANSWER_SCHEMA))


def request_chars(prompt: str) -> int:
    """Characters of everything a request sends as input (prompt, instructions, schema)."""
    return len(SYSTEM_PROMPT) + SCHEMA_CHARS + len(prompt)


@dataclass(frozen=True)
class Estimate:
    chars: int
    input_tokens: int
    output_tokens: int
    usd: float
    learned_from: int  # answered requests the guess is based on (0: fixed guesses)


def cost_usd(input_tokens: int, output_tokens: int, s: Settings) -> float:
    return (input_tokens * s.input_usd_per_million + output_tokens * s.output_usd_per_million
            ) / 1_000_000 * BATCH_PRICE_FACTOR


def estimate(chars: int, requests: int, s: Settings, history: db.TokenHistory | None) -> Estimate:
    if history and history.input_tokens and history.chars:
        chars_per_token = history.chars / history.input_tokens
        output_per_request = history.output_tokens / history.requests
        learned_from = history.requests
    else:
        chars_per_token, output_per_request, learned_from = (
            CHARS_PER_TOKEN_GUESS, OUTPUT_TOKENS_GUESS, 0)
    input_tokens = round(chars / chars_per_token)
    output_tokens = round(requests * output_per_request)
    return Estimate(chars, input_tokens, output_tokens,
                    cost_usd(input_tokens, output_tokens, s), learned_from)


# --- 4. Read the answers -------------------------------------------------------------------


@dataclass(frozen=True)
class Theme:
    category: str
    label: str
    summary: str
    reviews: list[int]  # numbers in the prompt
    example: int


def parse_answer(text: str, count: int) -> list[Theme]:
    """Themes from the model's JSON. Review numbers outside 1..count are dropped, and so are
    themes left without reviews. Raises ValueError if the text is not the expected JSON."""
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("themes"), list):
        raise ValueError("no themes list")
    themes = []
    for item in data["themes"]:
        if not isinstance(item, dict):
            continue
        numbers = []
        for n in item.get("reviews") or []:
            if isinstance(n, int) and 1 <= n <= count and n not in numbers:
                numbers.append(n)
        if not numbers:
            continue
        category = item.get("category")
        example = item.get("example")
        themes.append(Theme(
            category if category in CATEGORIES else "other",
            one_line(str(item.get("label") or ""), 80) or "(no label)",
            one_line(str(item.get("summary") or ""), 400),
            numbers,
            example if example in numbers else numbers[0],
        ))
        if len(themes) == MAX_THEMES:
            break
    return themes


def custom_id(steam_appid: int) -> str:
    return f"app-{steam_appid}"


def appid_of(custom: str) -> int | None:
    prefix, _, number = custom.partition("-")
    return int(number) if prefix == "app" and number.isdigit() else None


def read_results(
    results: list[llm.BatchResult], sent: dict[int, dict[int, str]]
) -> tuple[list[db.RequestOutcome], list[db.ThemeRow]]:
    """Turn a batch's results into what is stored: one outcome per request and the themes."""
    outcomes: dict[int, db.RequestOutcome] = {}
    themes: list[db.ThemeRow] = []
    for result in results:
        appid = appid_of(result.custom_id)
        if appid is None or appid not in sent:
            continue
        if result.kind != "succeeded" or not result.message:
            outcomes[appid] = db.RequestOutcome(appid, result.kind, error=result.error)
            continue
        message = result.message
        input_tokens, output_tokens = llm.token_usage(message)
        stop = message.get("stop_reason")
        status, error, found = "ok", None, []
        if stop == "refusal":
            status = "refused"
        elif stop == "max_tokens":
            status, error = "truncated", "the answer hit max_output_tokens"
        else:
            try:
                found = parse_answer(llm.answer_text(message), len(sent[appid]))
            except ValueError as exc:
                status, error = "invalid", f"answer is not the expected JSON: {exc}"[:300]
        outcomes[appid] = db.RequestOutcome(appid, status, input_tokens, output_tokens, error)
        numbers = sent[appid]
        for position, theme in enumerate(found, start=1):
            themes.append(db.ThemeRow(
                appid, position, theme.category, theme.label, theme.summary,
                numbers[theme.example], [numbers[n] for n in theme.reviews],
            ))
    for appid in sent:
        outcomes.setdefault(appid, db.RequestOutcome(appid, "missing",
                                                     error="no result for this request"))
    return list(outcomes.values()), themes


# --- radar complaints run ------------------------------------------------------------------


def money(usd: float) -> str:
    return f"${usd:,.2f}" if usd >= 0.01 or usd == 0 else f"${usd:,.4f}"


def print_plan(plan: Plan, est: Estimate, s: Settings, local: str, spent: float, month: str) -> None:
    reviews = sum(len(g.reviews) for g in plan.games)
    local_count = sum(g.local for g in plan.games)
    print(f"Negative Steam reviews written {plan.period.local()} (local time)")
    print(f"  {len(plan.games)} games with at least {s.min_negative_reviews} negative reviews "
          f"({plan.skipped_games} games with fewer are skipped)")
    print(f"  {reviews:,} reviews to send ({local_count:,} {local.capitalize()}), "
          f"{est.chars:,} characters with the instructions")
    basis = (f"from {est.learned_from:,} earlier answers" if est.learned_from
             else "a rough guess until a first run shows the real numbers")
    print(f"  Estimate: ~{est.input_tokens:,} input and ~{est.output_tokens:,} output tokens "
          f"({basis})")
    if s.input_usd_per_million and s.output_usd_per_million:
        print(f"  Cost at the prices in config.toml: ~{money(est.usd)} (batch price, half the "
              "list price)")
    else:
        print("  Cost: unknown, the model's prices are not set in config.toml [complaints]")
    print(f"  Spent in {month}: {money(spent)} of the {money(s.monthly_budget_usd)} monthly "
          "budget")
    if plan.games:
        print(f"\n  {'Game':<36} {'Reviews':>7} {local.capitalize():>8} {'In period':>9}")
        for game in plan.games[:SHOW_GAMES]:
            print(f"  {one_line(game.name, 36):<36} {len(game.reviews):>7} {game.local:>8} "
                  f"{game.available:>9}")
        if len(plan.games) > SHOW_GAMES:
            print(f"  ... and {len(plan.games) - SHOW_GAMES} more")


def setup_problems(s: Settings) -> list[str]:
    """What is missing before a batch can be sent (keys are checked separately)."""
    problems = []
    if s.input_usd_per_million <= 0 or s.output_usd_per_million <= 0:
        problems.append("set the model's prices in config.toml [complaints] "
                        "(input_usd_per_million, output_usd_per_million)")
    if s.monthly_budget_usd <= 0:
        problems.append("set monthly_budget_usd in config.toml [complaints]")
    return problems


def wait_for(
    client: llm.LlmClient, batch_id: str, minutes: float,
    sleep: Callable[[float], None], clock: Callable[[], float],
) -> llm.Batch:
    """Check the batch every POLL_SECONDS until it has ended or `minutes` have passed."""
    deadline = clock() + minutes * 60
    last_line = ""
    while True:
        batch = client.get_batch(batch_id)
        if batch.status == "ended":
            return batch
        done = sum(v for k, v in batch.counts.items() if k != "processing")
        line = f"  in progress: {done} of {done + batch.counts.get('processing', 0)} answered"
        if line != last_line:
            print(line, flush=True)
            last_line = line
        if clock() >= deadline:
            return batch
        sleep(POLL_SECONDS)


def collect_batch(
    conn: Any, client: llm.LlmClient, batch: db.LlmBatchRow, s: Settings
) -> tuple[list[db.RequestOutcome], float]:
    """Download an ended batch's results and store them. Returns the outcomes and the cost."""
    sent = db.complaint_inputs(conn, batch.batch_id)
    outcomes, themes = read_results(client.results(batch.batch_id), sent)
    usd = cost_usd(sum(o.input_tokens or 0 for o in outcomes),
                   sum(o.output_tokens or 0 for o in outcomes), s)
    with conn:
        db.save_batch_results(conn, batch.batch_id, db.utc_now(), outcomes, themes, usd)
    return outcomes, usd


def print_outcomes(outcomes: list[db.RequestOutcome], usd: float) -> None:
    by_status: dict[str, int] = {}
    for o in outcomes:
        by_status[o.status] = by_status.get(o.status, 0) + 1
    parts = ", ".join(f"{n} {status}" for status, n in sorted(by_status.items()))
    print(f"Batch ended: {parts}; cost {money(usd)}")


def run_complaints(
    conn: Any,
    config: dict[str, Any],
    *,
    dry_run: bool = False,
    limit: int | None = None,
    force: bool = False,
    wait_minutes: float = DEFAULT_WAIT_MINUTES,
    now: datetime | None = None,
    http: httpx.Client | None = None,
    env: Callable[[str], str] = require_env,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Exit code 0 when the plan was shown, a batch was sent or collected (or is still
    running); 1 when something is missing or the API refused."""
    s = settings(config)
    now = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    pending = db.newest_batch(conn, "in_progress")
    if dry_run:
        if pending:
            print(f"Note: the batch sent {pending.created_at[:16]} is still in progress; "
                  "`radar complaints run` checks it.\n")
        show_plan(conn, config, s, now, limit)
        return 0

    try:
        api_key = env(llm.KEY_VAR)
        model = env(llm.MODEL_VAR)
    except MissingSecretError as exc:
        print(f"{exc}\nBoth {llm.KEY_VAR} and {llm.MODEL_VAR} are needed in .env.")
        return 1
    own_http = http is None
    http = http or make_client(config)
    try:
        client = llm.LlmClient(http, api_key, sleep=sleep)
        if pending:
            return check_pending(conn, config, client, pending, s, wait_minutes, sleep, clock)
        return send_batch(conn, config, client, model, s, now, limit, force, wait_minutes,
                          sleep, clock)
    except (llm.LlmError, httpx.HTTPError) as exc:
        print(f"The language model API call failed: {exc}")
        return 1
    finally:
        if own_http:
            http.close()


def show_plan(conn: Any, config: dict[str, Any], s: Settings, now: datetime,
              limit: int | None) -> Plan:
    plan = make_plan(conn, config, s, now, limit)
    chars = sum(request_chars(user_prompt(g, s.max_review_chars)) for g in plan.games)
    est = estimate(chars, len(plan.games), s, db.token_history(conn))
    month = now.strftime("%Y-%m")
    print_plan(plan, est, s, local_language(config), db.month_spending(conn, month), month)
    return plan


def check_pending(
    conn: Any, config: dict[str, Any], client: llm.LlmClient, pending: db.LlmBatchRow,
    s: Settings, wait_minutes: float, sleep: Callable[[float], None], clock: Callable[[], float],
) -> int:
    print(f"Checking the batch sent {pending.created_at[:16]} ({pending.requests} games)")
    batch = wait_for(client, pending.batch_id, wait_minutes, sleep, clock)
    if batch.status != "ended":
        print("Not ready yet. Run `radar complaints run` again later "
              "(a batch can take up to 24 hours, usually less than one).")
        return 0
    outcomes, usd = collect_batch(conn, client, pending, s)
    print_outcomes(outcomes, usd)
    print()
    show_complaints(conn, config)
    return 0


def send_batch(
    conn: Any, config: dict[str, Any], client: llm.LlmClient, model: str, s: Settings,
    now: datetime, limit: int | None, force: bool, wait_minutes: float,
    sleep: Callable[[float], None], clock: Callable[[], float],
) -> int:
    problems = setup_problems(s)
    if problems:
        print("Before the first run:\n" + "\n".join(f"  - {p}" for p in problems))
        return 1
    last = db.newest_batch(conn)
    if last and not force:
        due = datetime.fromisoformat(last.created_at) + timedelta(days=s.min_days_between_runs)
        if now < due:
            print(f"The last batch was sent {last.created_at[:16]} UTC; the next is due "
                  f"{due.isoformat()[:16]} UTC. `--force` sends one anyway.")
            return 0
    plan = make_plan(conn, config, s, now, limit)
    if not plan.games:
        print("No game has enough negative reviews in the period; nothing to send.")
        return 0
    prompts = {g.steam_appid: user_prompt(g, s.max_review_chars) for g in plan.games}
    chars = {appid: request_chars(p) for appid, p in prompts.items()}
    est = estimate(sum(chars.values()), len(plan.games), s, db.token_history(conn))
    month = now.strftime("%Y-%m")
    spent = db.month_spending(conn, month)
    print_plan(plan, est, s, local_language(config), spent, month)
    if spent + est.usd > s.monthly_budget_usd:
        print(f"\nNot sent: {money(spent)} spent + ~{money(est.usd)} estimated is more than the "
              f"{money(s.monthly_budget_usd)} monthly budget. Raise monthly_budget_usd, or send "
              "fewer games with --limit.")
        return 1

    requests = [{"custom_id": custom_id(appid), "params": request_params(model, s, prompt)}
                for appid, prompt in prompts.items()]
    batch = client.create_batch(requests)
    start, end = plan.period.bounds()
    with conn:
        db.save_sent_batch(
            conn,
            db.LlmBatchRow(batch.id, now.isoformat(), model, start, end, len(requests),
                           est.usd, "in_progress"),
            [(appid, chars[appid]) for appid in prompts],
            [(g.steam_appid, number, review.recommendationid)
             for g in plan.games for number, review in enumerate(g.reviews, start=1)],
        )
    print(f"\nSent {len(requests)} requests as one batch. Waiting up to {wait_minutes:g} minutes "
          "for the answers...")
    pending = db.newest_batch(conn, "in_progress")
    return check_pending(conn, config, client, pending, s, wait_minutes, sleep, clock)


# --- radar complaints show -----------------------------------------------------------------


def share(part: int, whole: int) -> str:
    return f"{part / whole:>4.0%}" if whole else "   -"


def quote(review: db.NegativeReview | None) -> str:
    if review is None:
        return ""
    hours = "?" if review.playtime_hours is None else f"{review.playtime_hours:g}"
    return f"\"{one_line(review.text, QUOTE_CHARS)}\" ({review.language}, {hours} h)"


def show_complaints(
    conn: Any, config: dict[str, Any], games_shown: int = SHOW_GAMES, game: str | None = None
) -> int:
    """Print the newest ended batch's results. Returns the number of games shown."""
    batch = db.newest_batch(conn, "ended")
    if batch is None:
        pending = db.newest_batch(conn, "in_progress")
        if pending:
            print(f"The batch sent {pending.created_at[:16]} UTC is still in progress. "
                  "`radar complaints run` checks it.")
        else:
            print("No complaint analysis yet. `radar complaints run --dry-run` shows what a "
                  "run would send and cost.")
        return 0
    local = local_language(config)
    label = local.capitalize()
    analysed = db.analysed_games(conn, batch.batch_id, local)
    ok = [g for g in analysed if g.status == "ok"]
    total = sum(g.reviews for g in ok)
    total_local = sum(g.local_reviews for g in ok)
    names = db.steam_app_names(conn)
    period = Period(datetime.fromisoformat(batch.period_start),
                    datetime.fromisoformat(batch.period_end))

    print(f"Complaints in negative Steam reviews written {period.local()} (local time)")
    print(f"{len(ok)} games answered, {total:,} reviews ({total_local:,} {label}); "
          f"cost {money(batch.cost_usd or 0)}")
    failed = [g for g in analysed if g.status != "ok"]
    if failed:
        reasons: dict[str, int] = {}
        for g in failed:
            reasons[g.status] = reasons.get(g.status, 0) + 1
        print(f"No answer for {len(failed)} games: "
              + ", ".join(f"{n} {r}" for r, n in sorted(reasons.items())))

    if game is None:
        print(f"\n{'Category':<18} {'Games':>5}   {'Reviews':>13}   {label:>13}")
        for c in db.category_counts(conn, batch.batch_id, local):
            print(f"{c.category:<18} {c.games:>5}   {c.reviews:>7,} {share(c.reviews, total)}"
                  f"   {c.local_reviews:>7,} {share(c.local_reviews, total_local)}")
        print("(Share of all reviews sent; a review can make several complaints.)")

    themes: dict[int, list[db.ThemeCount]] = {}
    for t in db.theme_counts(conn, batch.batch_id, local):
        themes.setdefault(t.steam_appid, []).append(t)
    if game is None:
        chosen = ok[:games_shown]
        per_game = THEMES_PER_GAME
    else:
        needle = game.casefold()
        chosen = [g for g in ok if needle in names.get(g.steam_appid, "").casefold()]
        per_game = MAX_THEMES
        if not chosen:
            print(f"No analysed game's name contains {game!r}.")
            return 0
    examples = db.review_texts(conn, [t.example for g in chosen
                                      for t in themes.get(g.steam_appid, [])[:per_game]
                                      if t.example])
    for g in chosen:
        name = names.get(g.steam_appid, f"Steam app {g.steam_appid}")
        print(f"\n{name}: {g.reviews} reviews ({g.local_reviews} {label})")
        for t in themes.get(g.steam_appid, [])[:per_game]:
            print(f"  {t.reviews:>3} {share(t.reviews, g.reviews)}  {label} {t.local_reviews:>2}"
                  f" {share(t.local_reviews, g.local_reviews)}  [{t.category}] {t.label}")
            if t.summary:
                print(f"      {t.summary}")
            if t.example in examples:
                print(f"      {quote(examples[t.example])}")
    return len(chosen)
