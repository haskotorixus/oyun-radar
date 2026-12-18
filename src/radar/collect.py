"""Main entry point: `uv run python -m radar.collect`.

Collectors are added step by step; for now only database creation is available.
"""

import argparse

from radar import db
from radar.config import load_config, project_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="radar.collect",
        description="Collect game data from Twitch, Kick and Steam into SQLite.",
    )
    parser.add_argument(
        "--init-db",
        action="store_true",
        help="create the database and its tables (safe to run more than once)",
    )
    return parser.parse_args(argv)


def init_database() -> None:
    config = load_config()
    db_path = project_path(config["paths"]["db"])
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        tables = db.list_tables(conn)
    finally:
        conn.close()

    print(f"Database ready: {db_path}")
    print(f"Tables ({len(tables)}): {', '.join(tables)}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.init_db:
        init_database()
        return 0

    print("No collectors are implemented yet. Use --init-db to create the database.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
