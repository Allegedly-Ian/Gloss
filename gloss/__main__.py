"""CLI entrypoint for Gloss (`python3 -m gloss`)."""

from __future__ import annotations

import argparse
import getpass
import signal
import sys
import threading
from typing import Any, Callable, Sequence

from .config import ConfigStore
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
        help="Suppress startup prompts, startup banner, and per-request HTTP access logs.",
    )
    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="Skip interactive startup prompt for missing LLM API keys.",
    )
    parser.add_argument(
        "--ephemeral-keys",
        action="store_true",
        help="Keep entered API keys in memory for this session only (never write API keys to secrets.json).",
    )
    return parser


def _is_interactive_tty(in_stream: Any = None, out_stream: Any = None) -> bool:
    try:
        if in_stream is None and out_stream is None:
            return bool(sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty())
        stdin = sys.stdin if in_stream is None else in_stream
        stdout = sys.stdout if out_stream is None else out_stream
        return bool(
            stdin is not None
            and stdout is not None
            and callable(getattr(stdin, "isatty", None))
            and callable(getattr(stdout, "isatty", None))
            and stdin.isatty()
            and stdout.isatty()
        )
    except Exception:
        return False


def prompt_for_missing_api_keys(
    config: ConfigStore,
    *,
    no_prompt: bool = False,
    quiet: bool = False,
    ephemeral_keys: bool = False,
    in_stream: Any = None,
    out_stream: Any = None,
    getpass_fn: Callable[[str], str] | None = None,
    input_fn: Callable[[str], str] | None = None,
) -> dict[str, bool]:
    """Prompt interactively via `getpass.getpass` for missing active provider API keys on TTY startup.

    Returns `{provider: persisted}` for any provider configured during the prompt.
    Never blocks non-TTY sessions or runs with `--no-prompt` / `--quiet`.
    """
    if no_prompt or quiet:
        return {}
    if not _is_interactive_tty(in_stream=in_stream, out_stream=out_stream):
        return {}

    missing = config.get_missing_active_providers()
    if not missing:
        return {}

    out = sys.stdout if out_stream is None else out_stream
    prompt_secret = getpass.getpass if getpass_fn is None else getpass_fn
    prompt_line = input if input_fn is None else input_fn
    force_ephemeral = bool(ephemeral_keys or config.ephemeral_only)

    print(
        "\nAPI key setup — active model slot(s) need an API key "
        "(press Enter to skip and use outline-only mode or configure later in the browser).",
        file=out,
        flush=True,
    )
    if force_ephemeral:
        print(
            "Session-only mode (--ephemeral-keys): entered keys stay in memory only and are never written to disk.",
            file=out,
            flush=True,
        )

    configured: dict[str, bool] = {}
    for item in missing:
        provider = item["provider"]
        label = item["label"]
        slots = item["slots"]
        slot_names = " & ".join(
            "Frontier Accuracy" if s == "frontier" else "Fast Coach" for s in slots
        )
        try:
            raw_key = prompt_secret(
                f"Enter {label} API key for {slot_names} (input hidden, Enter to skip): "
            )
        except EOFError:
            print(f"Skipped {label} API key setup.", file=out, flush=True)
            break

        cleaned_key = (raw_key or "").strip()
        if not cleaned_key:
            print(
                f"Skipped {label} — continuing without it (click 'Set API Key' in the browser anytime).",
                file=out,
                flush=True,
            )
            continue

        if force_ephemeral:
            persist = False
        else:
            try:
                choice = prompt_line(
                    "Remember this key locally in secrets.json (0600)? [Y/n] (n = session only in memory): "
                )
            except EOFError:
                choice = "n"
            persist = (choice or "").strip().lower() not in ("n", "no")

        try:
            updated = config.update_settings({"api_keys": {provider: cleaned_key}}, persist=persist)
        except ValueError as exc:
            print(
                f"Could not accept {label} API key: {config.redact_all_secrets(str(exc))}",
                file=out,
                flush=True,
            )
            continue

        masked = updated["providers"][provider]["masked_key"]
        configured[provider] = persist
        if persist:
            print(
                f"Saved {label} API key locally ({masked}, 0600 secrets.json).",
                file=out,
                flush=True,
            )
        else:
            print(
                f"Loaded {label} API key for this session only ({masked}, in memory).",
                file=out,
                flush=True,
            )

    return configured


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
        ephemeral_only=args.ephemeral_keys,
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

        if is_main_thread:
            prev_sigint = signal.getsignal(signal.SIGINT)
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)
            signals_installed = True

        prompt_for_missing_api_keys(
            app.config,
            no_prompt=args.no_prompt,
            quiet=args.quiet,
            ephemeral_keys=args.ephemeral_keys,
        )

        if not args.no_scheduler:
            app.scheduler.start()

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
