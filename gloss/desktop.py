"""Private child process for the Windows app. Standard input is its lifetime pipe."""

from contextlib import closing
import sys
import threading

from .server import AppContext, GlossHTTPServer


class DesktopServer(GlossHTTPServer):
    # Windows SO_REUSEADDR can permit a second listener on the same port.
    allow_reuse_address = False


def main() -> None:
    with closing(AppContext(enable_scheduler=False)) as app:
        with DesktopServer(('127.0.0.1', 0), app, quiet=True) as server:
            app.scheduler.start()
            thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
            thread.start()
            try:
                print(server.server_port, flush=True)
                # Even an abnormal exit of the parent closes its end of the pipe.
                sys.stdin.buffer.read(1)
            finally:
                server.shutdown()
                thread.join()


if __name__ == '__main__':
    main()
