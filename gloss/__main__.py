"""CLI entrypoint for Gloss (`python3 -m gloss`)."""

from __future__ import annotations

import argparse
import signal
import sys
from typing import Sequence

from .server import AppContext, GlossHTTPServer


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m gloss",
        description="Gloss: outline-driven academic philosophy writing environment.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Interface to bind (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port to bind (default: 8765; use 0 for an ephemeral port).",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Directory for gloss.db and secrets.json (default: $XDG_DATA_HOME/gloss or ~/.local/share/gloss).",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Explicit SQLite database file path override.",
    )
    parser.add_argument(
        "--no-scheduler",
        action="store_true",
        help="Disable the background hourly frontier accuracy scheduler.",
    )
    parser.add_argument(
        "--no-seed",
        action="store_true",
        help="Do not seed the built-in philosophy outline when the database is empty.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress per-request HTTP access logs.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    app = AppContext(
        data_dir=args.data_dir,
        db_path=args.db,
        enable_scheduler=not args.no_scheduler,
        seed_if_empty=not args.no_seed,
    )
    httpd = GlossHTTPServer((args.host, args.port), app, quiet=args.quiet)
    bound_host, bound_port = httpd.server_address[:2]

    def _handle_signal(signum: int, _frame: object) -> None:
        # Trigger server shutdown from a helper thread or flag? shutdown() must run off the serve_forever thread.
        raise KeyboardInterrupt()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    if not args.quiet:
        print(
            f"Gloss running at http://{bound_host}:{bound_port} "
            f"(data directory: {app.data_dir})",
            flush=True,
        )

    try:
        httpd.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        if not args.quiet:
            print("\nShutting down Gloss...", flush=True)
    finally:
        httpd.server_close()
        app.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
