"""Command line: `plexiac serve`, `plexiac sync`, `plexiac index-status`."""
from __future__ import annotations

import argparse
import asyncio
import sys

from plexiac import config, db, startup


def _serve(cfg: config.Config) -> int:
    from plexiac import lifecycle
    from plexiac.web.app import create_app
    # A stop signal cancels the renders, then runs the app's shutdown (which stops the crawler cleanly), then exits 0.
    return lifecycle.serve(create_app(cfg), host=cfg.host, port=cfg.port)


def _sync(cfg: config.Config) -> int:
    from plexiac.crawler.sync_all import sync_libraries
    from plexiac.crawler.worker import default_client_factory, open_connection
    from plexiac.plex.sync import sync_library

    con = db.open_database(cfg.db_path)
    try:
        client = default_client_factory(cfg, lambda: open_connection(cfg))()

        async def run() -> dict:
            try:
                return await sync_libraries(con, client, sync_library)
            finally:
                await client.aclose()
        stats = asyncio.run(run())
    except Exception as e:
        print(f"Sync failed: {e}", file=sys.stderr)
        return 1
    finally:
        con.close()
    for title, s in stats.items():
        print(f"{title}: {s}")
    return 0


def _index_status(cfg: config.Config) -> int:
    from plexiac.crawler.coverage import coverage
    from plexiac.crawler.worker import WORKABLE

    con = db.open_database(cfg.db_path)
    try:
        libraries = coverage(con)
        jobs = con.execute("SELECT j.lane, j.state, COUNT(*) " + WORKABLE + "GROUP BY j.lane, j.state ORDER BY j.lane, j.state").fetchall()
    finally:
        con.close()
    if not libraries:
        print("No libraries yet. Run `plexiac sync` first.")
    for lib in libraries:
        print(f"{lib['title']} ({lib['total']} items)")
        for state, bucket in sorted(lib["states"].items()):
            sources = ", ".join(f"{k} {v}" for k, v in sorted(bucket["sources"].items()))
            print(f"  {state:<9}{bucket['total']:>7}  ({sources})")
    if jobs:
        print("Jobs: " + ", ".join(f"{lane} {state} {n}" for lane, state, n in jobs))
    return 0


COMMANDS = {"serve": _serve, "sync": _sync, "index-status": _index_status}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="plexiac", description="Search the dialogue of a Plex library.")
    parser.add_argument("command", choices=COMMANDS)
    args = parser.parse_args(argv)
    cfg = config.load()
    problem = startup.check_data_dir(cfg) if args.command in ("serve", "sync") else None
    problem = problem or db.schema_problem(cfg.db_path)       # every command opens the database
    if problem:
        print(problem, file=sys.stderr)
        return startup.EX_CONFIG
    return COMMANDS[args.command](cfg)


if __name__ == "__main__":
    sys.exit(main())
