"""Command line: `plexiac serve`, `plexiac sync`, `plexiac index-status`, `plexiac rebuild-index`."""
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
    from plexiac import settings
    from plexiac.crawler.coverage import coverage
    from plexiac.crawler.worker import WORKABLE, switched_off_readers

    con = db.open_database(cfg.db_path)
    try:
        libraries = coverage(con)
        jobs = con.execute("SELECT j.lane, j.state, COUNT(*) " + WORKABLE + "GROUP BY j.lane, j.state ORDER BY j.lane, j.state").fetchall()
        off = switched_off_readers(settings.all(con))
    finally:
        con.close()
    if not libraries:
        print("No libraries yet. Run `plexiac sync` first.")
    for lib in libraries:
        print(f"{lib['title']} ({lib['total']} items)")
        for state, bucket in sorted(lib["states"].items()):
            sources = ", ".join(f"{k} {v}" for k, v in sorted(bucket["sources"].items()))
            print(f"  {state:<9}{bucket['total']:>7}  ({sources})")
    # A reader that is switched off (or that this version lacks) never runs: its titles are not work waiting.
    waiting = [(lane, state, n) for lane, state, n in jobs if lane not in off]
    if waiting:
        print("Jobs: " + ", ".join(f"{lane} {state} {n}" for lane, state, n in waiting))
    could = [f"{lane} {n}" for lane, state, n in jobs if lane in off and state == "pending"]
    if could:
        print("Switched off, could read: " + ", ".join(could))
    return 0


def _rebuild_index(cfg: config.Config) -> int:
    from plexiac.index.maintenance import rebuild_index

    con = db.open_database(cfg.db_path)
    try:
        done = rebuild_index(con, progress=lambda n, total: print(f"{n} of {total} titles", file=sys.stderr, flush=True))
    finally:
        con.close()
    print(file=sys.stderr)
    print(f"Reset {done['items']} titles; the server (or `plexiac sync`) reads them again.")
    return 0


COMMANDS = {"serve": _serve, "sync": _sync, "index-status": _index_status, "rebuild-index": _rebuild_index}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="plexiac", description="Search the dialogue of a Plex library.")
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--yes", action="store_true", help="rebuild-index: do it without asking")
    args = parser.parse_args(argv)
    if args.command == "rebuild-index" and not args.yes:
        print("This empties the search index; every title is read again, which can take hours. Saved pictures, "
              "settings and the Plex sign-in stay.", file=sys.stderr)
        print("Run it again with --yes to go ahead.", file=sys.stderr)
        return 2
    cfg = config.load()
    problem = startup.check_data_dir(cfg) if args.command in ("serve", "sync", "rebuild-index") else None
    problem = problem or db.schema_problem(cfg.db_path)       # every command opens the database
    if problem:
        print(problem, file=sys.stderr)
        return startup.EX_CONFIG
    return COMMANDS[args.command](cfg)


if __name__ == "__main__":
    sys.exit(main())
