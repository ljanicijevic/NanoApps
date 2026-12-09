"""Command line: ``PYTHONPATH=host python3 -m nanoclaude run [options]``.

    --backend mock|claude|api      (default: claude)
    --fake PATH                    use the file-backed fake device at PATH instead of USB
    --inject TEXT                  send one DEBUG_INJECT with TEXT after the handshake
    --screenshot                   after END, send the debug screenshot frame
    --exit-after-end               exit 0 after the first END (non-zero on ERROR or timeout)
    --timeout SECONDS
    --log FILE                     append a JSON-lines transcript of frames sent and received

Exit codes: 0 success; 1 the first END was not OK, an ERROR ended it, or the
screenshot failed; 2 setup error (including a backend that cannot be
created); 3 the USB link was lost and could not be reopened; 124 timeout
while waiting for --exit-after-end; 130 interrupted. On an unexpected
exception the log gets an "exception" and an "exit" event (code null) and
the traceback propagates.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys

from .daemon import (EXIT_SETUP, Daemon, FrameLog, stderr_say)


class SetupError(Exception):
    """A setup problem reported with exit code 2."""


def make_backend(name: str):
    """Returns (backend, description). Prefers the backends package (#5);
    falls back to the built-in stub for ``mock`` when it is not installed.
    Raises SetupError when the backend cannot be created."""
    if importlib.util.find_spec("nanoclaude.backends") is None:
        if name == "mock":
            from .stubbackend import StubBackend
            return StubBackend(), "built-in stub (nanoclaude.backends not installed)"
        raise SetupError(f"backend {name!r} needs nanoclaude.backends (#5), "
                         "which is not installed; use --backend mock")
    try:
        from .backends import get_backend
        return get_backend(name), f"nanoclaude.backends {name!r}"
    except Exception as e:       # BackendError, ImportError of an optional SDK, ...
        raise SetupError(f"backend {name!r} is not available: {e}") from None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python3 -m nanoclaude")
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run the host daemon")
    run.add_argument("--backend", choices=("mock", "claude", "api"), default="claude")
    run.add_argument("--fake", metavar="PATH",
                     help="use the file-backed fake device at PATH instead of USB")
    run.add_argument("--inject", metavar="TEXT",
                     help="send one DEBUG_INJECT with TEXT after the handshake")
    run.add_argument("--screenshot", action="store_true",
                     help="after END, send the debug screenshot frame")
    run.add_argument("--exit-after-end", action="store_true",
                     help="exit 0 after the first END (non-zero on ERROR or timeout)")
    run.add_argument("--timeout", type=float, metavar="SECONDS")
    run.add_argument("--log", metavar="FILE",
                     help="append a JSON-lines transcript of frames sent and received")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.timeout is not None and args.timeout <= 0:
        print("nanoclaude: --timeout must be positive", file=sys.stderr)
        return EXIT_SETUP
    try:
        backend, desc = make_backend(args.backend)
    except SetupError as e:
        print(f"nanoclaude: {e}", file=sys.stderr)
        return EXIT_SETUP
    stderr_say(f"backend: {desc}")

    reopen = None
    if args.fake:
        from .fakedev import FakeDevice
        transport = FakeDevice(args.fake)
        stderr_say(f"fake device at {args.fake}")
    else:
        import subprocess
        from .transport import TransportError, UsbTransport
        try:
            transport = UsbTransport()
        except (TransportError, OSError, subprocess.CalledProcessError) as e:
            print(f"nanoclaude: cannot open the iPod: {e}", file=sys.stderr)
            return EXIT_SETUP
        reopen = UsbTransport

    log = FrameLog(args.log) if args.log else None
    if log:
        log.event("start", backend=desc, fake=bool(args.fake), inject=args.inject is not None,
                  screenshot=args.screenshot, exit_after_end=args.exit_after_end)
    daemon = Daemon(transport, backend, log=log, inject=args.inject,
                    screenshot=args.screenshot, exit_after_end=args.exit_after_end,
                    reopen=reopen, say=stderr_say)
    code = None
    try:
        code = daemon.run(timeout=args.timeout)
    except KeyboardInterrupt:
        code = 130
    except BaseException as e:
        if log:
            log.event("exception", error=f"{type(e).__name__}: {e}")
        raise
    finally:
        try:
            daemon.transport.close()
        except Exception:
            pass
        if log:
            log.event("exit", code=code)
            log.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
