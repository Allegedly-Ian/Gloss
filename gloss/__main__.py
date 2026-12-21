"""CLI entrypoint for Gloss (`python3 -m gloss`)."""

from __future__ import annotations

import argparse
import signal
import sys
import threading
from typing import Any, Sequence

from .server import AppContext, GlossHTTPServer, _is_loopback_host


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


def _format_bind_url(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"http://[{host}]:{port}"
    return f"http://{host}:{port}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.port < 0 or args.port > 65535:
        parser.error(f"--port must be between 0 and 65535 (got {args.port}).")

    # Initialize AppContext with scheduler deferred until the HTTP socket binds cleanly.
    app = AppContext(
        data_dir=args.data_dir,
        db_path=args.db,
        enable_scheduler=False,
        seed_if_empty=not args.no_seed,
    )
    httpd: GlossHTTPServer | None = None
    in_shutdown = False
    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigint: Any = None
    prev_sigterm: Any = None
    signals_installed = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal in_shutdown
        if in_shutdown:
            # Ignore repeated SIGINT/SIGTERM while closing SQLite & scheduler cleanly.
            return
        in_shutdown = True
        raise KeyboardInterrupt()

    try:
        httpd = GlossHTTPServer((args.host, args.port), app, quiet=args.quiet)
        bound_host, bound_port = httpd.server_address[:2]

        if not args.no_scheduler:
            app.scheduler.start()

        if is_main_thread:
            prev_sigint = signal.getsignal(signal.SIGINT)
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)
            signals_installed = True

        if not _is_loopback_host(bound_host):
            print(
                f"WARNING: Gloss is bound to non-loopback interface '{bound_host}'. "
                "Gloss has no built-in user authentication; do not expose it directly to untrusted networks.",
                file=sys.stderr,
                flush=True,
            )

        if not args.quiet:
            print(
                f"Gloss running at {_format_bind_url(bound_host, bound_port)} "
                f"(data directory: {app.data_dir})",
                flush=True,
            )

        httpd.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        if not args.quiet:
            print("\nShutting down Gloss...", flush=True)
    finally:
        in_shutdown = True
        try:
            if httpd is not None:
                httpd.server_close()
        finally:
            try:
                app.close()
            finally:
                if signals_installed and is_main_thread:
                    signal.signal(signal.SIGINT, prev_sigint)
                    signal.signal(signal.SIGTERM, prev_sigterm)

    return 0


if __name__ == "__main__":
    sys.exit(main())
