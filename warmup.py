#!/usr/bin/env python3
"""Unified launcher for Codex Warmup: WebView2 GUI by default, CLI/background with args."""

import sys

from codex_warmup.cli import main as cli_main, setup_logging
from codex_warmup.config import load_config
from codex_warmup.gui import launch_gui


def main() -> int:
    args = sys.argv[1:]
    if not args or args[0] in ("gui", "--minimized"):
        minimized = "--minimized" in args
        cfg = load_config()
        setup_logging(cfg, verbose=False)
        return launch_gui(minimized=minimized)
    return cli_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
