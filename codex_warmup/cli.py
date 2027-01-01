"""Command-line interface and rotating redacted logging for codex-warmup."""

from __future__ import annotations

import argparse
import datetime
import logging
import logging.handlers
import pathlib
import sys
import time

from .autostart import install_autostart, uninstall_autostart
from .codex_client import find_codex_exe, probe_rate_limits
from .config import AppConfig, DEFAULT_CONFIG_PATH, load_config
from .lock import FileLock, LockError
from .scheduler import is_primary_window_active, run_cycle
from .security import RedactingFilter
from .state import StateStore
from .switcher import load_accounts


def setup_logging(cfg: AppConfig, verbose: bool = False) -> None:
    log_path = pathlib.Path(cfg.log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger("codex_warmup")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers.clear()

    redactor = RedactingFilter()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    fh = logging.handlers.RotatingFileHandler(
        log_path,
        maxBytes=cfg.log_max_bytes,
        backupCount=cfg.log_backup_count,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    fh.addFilter(redactor)
    root.addHandler(fh)

    if sys.stdout and hasattr(sys.stdout, "isatty"):
        sh = logging.StreamHandler(sys.stdout)
        sh.setLevel(logging.DEBUG if verbose else logging.WARNING)
        sh.setFormatter(fmt)
        sh.addFilter(redactor)
        root.addHandler(sh)


def _fmt_ts(ts: float | int | None) -> str:
    if ts is None:
        return "-"
    dt = datetime.datetime.fromtimestamp(ts)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _fmt_remaining(ts: float | int | None) -> str:
    if ts is None:
        return "-"
    diff = int(ts - time.time())
    if diff <= 0:
        return "now"
    h, rem = divmod(diff, 3600)
    m = rem // 60
    if h > 0:
        return f"in {h}h {m:02d}m"
    return f"in {m}m"


def cmd_status(cfg: AppConfig, live_probe: bool = True) -> int:
    store = StateStore(cfg.state_file)
    accounts = load_accounts(cfg)
    codex_exe = find_codex_exe(cfg.codex_exe) if live_probe else None

    print(f"Codex Warmup | model={cfg.model} | effort={cfg.reasoning_effort} | mode={cfg.mode}")
    if codex_exe:
        print(f"Codex CLI: {codex_exe}")
    print(f"Quiet hours: {'ON (' + cfg.quiet_hours.start + '-' + cfg.quiet_hours.end + ')' if cfg.quiet_hours.enabled else 'OFF'}")
    print("-" * 105)
    print(f"{'Account':<28} {'Plan':<6} {'5h Window':<14} {'5h Reset (local)':<22} {'7d Used':<8} {'Next Check':<22} {'Status'}")
    print("-" * 105)

    now_ts = time.time()
    for acc in accounts:
        st = store.get(acc.id, acc.label)
        active = st.window_active
        p_used = st.primary_used_percent
        p_reset = st.primary_reset_at
        s_used = st.secondary_used_percent
        status_str = st.status if acc.enabled else "disabled"

        if live_probe and acc.enabled and codex_exe:
            snap = probe_rate_limits(cfg, codex_exe, acc)
            if snap.ok:
                active, _ = is_primary_window_active(snap, st, now_ts)
                p_used = snap.primary.used_percent if snap.primary else None
                p_reset = snap.primary.resets_at if snap.primary else None
                s_used = snap.secondary.used_percent if snap.secondary else None
                if snap.secondary and snap.secondary.used_percent >= 100:
                    status_str = "weekly_exhausted"
                elif not st.paused:
                    status_str = "ok"
            else:
                status_str = "auth_error" if snap.auth_error else "probe_error"

        win_str = f"ACTIVE ({p_used}%)" if active else f"IDLE ({p_used if p_used is not None else '?'}%)"
        reset_str = f"{_fmt_ts(p_reset)}" if active and p_reset else "-"
        sec_str = f"{s_used}%" if s_used is not None else "-"
        nxt_str = f"{_fmt_ts(st.next_check_at)} ({_fmt_remaining(st.next_check_at)})" if st.next_check_at else "-"
        tag = "*" if acc.is_active_in_switcher else " "
        print(f"{tag}{acc.label:<27} {acc.plan_type:<6} {win_str:<14} {reset_str:<22} {sec_str:<8} {nxt_str:<22} {status_str}")

    print("-" * 105)
    print("* = active account in codex-switcher (isolated CODEX_HOME is used; active session is never overwritten)")
    return 0


def cmd_run_now(cfg: AppConfig, dry_run: bool, account_filter: str | None) -> int:
    try:
        with FileLock(cfg.lock_file, timeout_sec=5.0):
            store = StateStore(cfg.state_file)
            reports = run_cycle(
                cfg,
                store,
                force=True,
                dry_run=dry_run,
                account_filter=account_filter,
                wait_network=False,
            )
    except LockError as exc:
        print(f"Another instance of codex-warmup is already running ({exc}).")
        return 1

    mode_label = "DRY-RUN" if dry_run else "LIVE"
    print(f"=== run-now ({mode_label}) ===")
    for r in reports:
        reset_info = f" | reset={_fmt_ts(r.primary_reset_at)}" if r.primary_reset_at and r.window_active else ""
        nxt_info = f" | next={_fmt_ts(r.next_check_at)}" if r.next_check_at else ""
        print(f"  [{r.action:<14}] {r.label:<26} : {r.detail}{reset_info}{nxt_info}")
    return 0


def cmd_tick(cfg: AppConfig, wait_network: bool, startup_delay: bool) -> int:
    try:
        with FileLock(cfg.lock_file, timeout_sec=0.0):
            store = StateStore(cfg.state_file)
            run_cycle(
                cfg,
                store,
                force=False,
                dry_run=False,
                wait_network=wait_network,
                startup_delay=startup_delay,
            )
    except LockError:
        return 0
    return 0


def cmd_daemon(cfg: AppConfig) -> int:
    logger = logging.getLogger("codex_warmup.daemon")
    try:
        with FileLock(cfg.lock_file, timeout_sec=0.0):
            logger.info("Starting codex-warmup daemon (interval=%ds)...", cfg.check_interval_sec)
            first = True
            while True:
                store = StateStore(cfg.state_file)
                try:
                    run_cycle(
                        cfg,
                        store,
                        force=False,
                        dry_run=False,
                        wait_network=True,
                        startup_delay=first,
                    )
                except Exception as exc:
                    logger.exception("Unexpected error in daemon loop: %s", exc)
                first = False
                time.sleep(max(15, cfg.check_interval_sec))
    except LockError as exc:
        print(f"Another instance of codex-warmup is already running ({exc}).")
        return 1
    except KeyboardInterrupt:
        logger.info("Daemon stopped by user.")
        return 0


def cmd_resume(cfg: AppConfig, account_filter: str) -> int:
    store = StateStore(cfg.state_file)
    accounts = load_accounts(cfg)
    f = account_filter.strip().lower()
    resumed = 0
    for acc in accounts:
        if f in ("all", "*") or f in acc.id.lower() or f in acc.email.lower() or f in acc.masked_email.lower() or f in acc.label.lower():
            st = store.get(acc.id, acc.label)
            st.paused = False
            st.status = "ok"
            st.error_count = 0
            st.last_error = None
            st.next_check_at = None
            resumed += 1
            print(f"Resumed account: {acc.label} ({acc.id[:8]})")
    if resumed:
        store.save()
        return 0
    print(f"No account matched '{account_filter}'.")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="codex-warmup",
        description="Automatically warm up 5-hour ChatGPT Plus/Codex windows using codex-switcher accounts.",
    )
    parser.add_argument("--config", type=pathlib.Path, default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose console logging")

    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show status of all accounts and 5h windows")
    p_status.add_argument("--cached", action="store_true", help="Show cached state.json without live probe")

    p_run = sub.add_parser("run-now", help="Check all (or one) accounts immediately")
    p_run.add_argument("--dry-run", action="store_true", help="Show planned actions without sending any ping")
    p_run.add_argument("--account", type=str, default=None, help="Filter to a single account (id prefix or email part)")

    p_tick = sub.add_parser("tick", help="Lightweight periodic check (skips accounts not yet due)")
    p_tick.add_argument("--wait-network", action="store_true", help="Wait for internet connectivity if offline")
    p_tick.add_argument("--startup-delay", action="store_true", help="Sleep startup_delay_sec before network check")

    sub.add_parser("daemon", help="Run continuously in the background")

    p_resume = sub.add_parser("resume", help="Unpause an account after re-login in Codex Switcher")
    p_resume.add_argument("account", type=str, help="Account id prefix, masked email, or 'all'")

    sub.add_parser("install-autostart", help="Install Windows Task Scheduler autostart job")
    sub.add_parser("uninstall-autostart", help="Remove Windows Task Scheduler autostart job")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    setup_logging(cfg, verbose=args.verbose)

    if args.command == "status":
        return cmd_status(cfg, live_probe=not args.cached)
    if args.command == "run-now":
        return cmd_run_now(cfg, dry_run=args.dry_run, account_filter=args.account)
    if args.command == "tick":
        return cmd_tick(cfg, wait_network=args.wait_network, startup_delay=args.startup_delay)
    if args.command == "daemon":
        return cmd_daemon(cfg)
    if args.command == "resume":
        return cmd_resume(cfg, args.account)
    if args.command == "install-autostart":
        ok, msg = install_autostart(cfg, args.config if args.config != DEFAULT_CONFIG_PATH else None)
        print(msg)
        return 0 if ok else 1
    if args.command == "uninstall-autostart":
        ok, msg = uninstall_autostart()
        print(msg)
        return 0 if ok else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
