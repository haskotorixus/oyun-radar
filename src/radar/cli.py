"""The `radar` command: one entry point for collecting and looking at the data.

  radar collect [options]                  run every source that is due (see collect.py)
  radar top [SOURCE] [--lang CODE] [-n N]  top games of the newest snapshots in the database

Install it from the cloned repo with `uv tool install --editable .`, or from GitHub with
`uv tool install git+https://github.com/haskotorixus/oyun-radar`. Settings, keys, data and logs
live in the home folder (see config.py). Inside the repo, `uv run radar ...` works too.
"""

import argparse

from radar import collect, db, show
from radar.config import home_path, load_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="radar",
        description="Oyun Radar: which games are rising on Twitch, Kick and Steam.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    collect_parser = commands.add_parser(
        "collect", help="run every source that is due", description=collect.DESCRIPTION
    )
    collect.add_arguments(collect_parser)
    collect_parser.set_defaults(command_parser=collect_parser)

    top_parser = commands.add_parser(
        "top",
        help="top games of the newest Twitch, Kick and Steam snapshots",
        description="Print the top games of the newest snapshots in the database. "
        "Reads only; asks no API.",
    )
    top_parser.add_argument("source", nargs="?", choices=show.TOP_SOURCES,
                            help="only this source (default: all three)")
    top_parser.add_argument("--lang", metavar="CODE",
                            help="Twitch and Kick: only this language, "
                            "'all' or a code such as 'tr' (default: the languages in config.toml)")
    top_parser.add_argument("-n", type=collect.positive_int, default=show.TOP_N, metavar="N",
                            help=f"rows per table (default: {show.TOP_N})")
    top_parser.set_defaults(command_parser=top_parser)
    return parser


def run_top(args: argparse.Namespace) -> int:
    """Print the newest snapshots. Exit code 1 if there is nothing to show yet."""
    if args.source == "steam" and args.lang:
        args.command_parser.error("--lang is for twitch and kick; Steam has no language")
    config = load_config()
    db_path = home_path(config["paths"]["db"])
    if not db_path.is_file():
        print(f"No database yet at {db_path}. Run `radar collect` first.")
        return 1
    conn = db.connect(db_path)
    try:
        sources = (args.source,) if args.source else show.TOP_SOURCES
        printed = show.show_latest(conn, config, sources, args.lang, args.n)
    finally:
        conn.close()
    return 0 if printed else 1


def main(argv: list[str] | None = None) -> int:
    collect.replace_unprintable_output()
    args = build_parser().parse_args(argv)
    if args.command == "collect":
        collect.check_arguments(args.command_parser, args)
        return collect.run(args)
    return run_top(args)


if __name__ == "__main__":
    raise SystemExit(main())
