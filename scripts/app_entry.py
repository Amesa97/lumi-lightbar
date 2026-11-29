"""Finder and command-line entry point for the bundled app."""

import os
import sys

# Finder may start the bundle without attached standard streams.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

if __name__ == "__main__":
    args = [arg for arg in sys.argv[1:] if not arg.startswith("-psn_")]
    if args and args[0] != "daemon":
        from lightbar_proximity.cli import main

        raise SystemExit(main(args))
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyAccessory

        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    except Exception:
        pass
    from lightbar_proximity.cli import _setup_logging, main

    if args:
        raise SystemExit(main(args))
    _setup_logging()
    from lightbar_proximity.menubar import run_menubar_daemon

    raise SystemExit(run_menubar_daemon(show_controls=True))
