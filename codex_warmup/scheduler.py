"""Core scheduling, network readiness, quiet hours, and warmup decision logic."""

from __future__ import annotations

import datetime
import logging
import random
import socket
import time
from dataclasses import dataclass

from .codex_client import RateLimitSnapshot, find_codex_exe, probe_rate_limits, send_warmup_ping
from .config import AppConfig
from .notify import send_toast
from .state import AccountState, StateStore
from .switcher import SwitcherAccount, load_accounts, switch_active_account

logger = logging.getLogger("codex_warmup.scheduler")


@dataclass
class AccountActionReport:
    account_id: str
    label: str
    action: str  # skip_disabled | skip_paused | skip_quiet | skip_not_due | skip_active | skip_weekly | dry_run_ping | pinged | error
    detail: str
    window_active: bool | None = None
    primary_used_percent: int | None = None
    primary_reset_at: int | None = None
    secondary_used_percent: int | None = None
    next_check_at: float | None = None


def check_internet(timeout: float = 3.0) -> bool:
    """Lightweight TCP reachability check without HTTP spam."""
    targets = [("chatgpt.com", 443), ("1.1.1.1", 443)]
    for host, port in targets:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def wait_for_internet(max_wait_sec: int, initial_delay_sec: int = 0) -> bool:
    """Optionally sleep initial_delay_sec, then wait until internet is reachable."""
    if initial_delay_sec > 0:
        logger.info("Waiting %ds startup delay before checking network...", initial_delay_sec)
        time.sleep(initial_delay_sec)

    deadline = time.monotonic() + max(1, max_wait_sec)
    attempt = 0
    while True:
        if check_internet():
            return True
        attempt += 1
        if time.monotonic() >= deadline:
            logger.warning("Internet not reachable after %ds (%d attempts).", max_wait_sec, attempt)
            return False
        sleep_s = min(15, 2 * attempt)
        logger.info("Network not ready yet (attempt %d); retrying in %ds...", attempt, sleep_s)
        time.sleep(sleep_s)


def _parse_hhmm(value: str) -> tuple[int, int]:
    parts = value.strip().split(":")
    return int(parts[0]) % 24, int(parts[1]) % 60


def is_quiet_hours(cfg: AppConfig, now_dt: datetime.datetime | None = None) -> bool:
    """Check whether local time falls inside configured quiet_hours."""
    if not cfg.quiet_hours.enabled:
        return False
    now_dt = now_dt or datetime.datetime.now()
    cur = now_dt.hour * 60 + now_dt.minute
    sh, sm = _parse_hhmm(cfg.quiet_hours.start)
    eh, em = _parse_hhmm(cfg.quiet_hours.end)
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= cur < end_m
    # Overnight range, e.g. 23:00 -> 07:00
    return cur >= start_m or cur < end_m


def _next_quiet_end_timestamp(cfg: AppConfig, now_dt: datetime.datetime | None = None) -> float:
    now_dt = now_dt or datetime.datetime.now()
    eh, em = _parse_hhmm(cfg.quiet_hours.end)
    target = now_dt.replace(hour=eh, minute=em, second=0, microsecond=0)
    if target <= now_dt:
        target += datetime.timedelta(days=1)
    return target.timestamp() + random.randint(15, 60)


def _compute_post_reset_check(cfg: AppConfig, reset_at: int) -> float:
    jitter = random.randint(0, max(0, cfg.jitter_max_sec))
    return float(reset_at) + max(0, cfg.post_reset_buffer_sec) + jitter


def _compute_backoff_sec(error_count: int) -> int:
    base = min(3600, 60 * (2 ** max(0, error_count - 1)))
    return base + random.randint(5, 30)


def is_primary_window_active(
    snap: RateLimitSnapshot,
    st: AccountState,
    now_ts: float,
) -> tuple[bool, str]:
    """Determine whether the 5-hour primary window is currently running.

    Important Codex API quirk discovered on real ChatGPT Plus accounts:
    When a 5-hour window is NOT started yet, `primary.usedPercent` is 0 AND
    `primary.resetsAt` floats at `now + 300 minutes` (windowDurationMins * 60).
    Once started, either `usedPercent > 0`, OR `resetsAt` freezes at `T_start + 300m`
    (so it stops advancing with `now + 300m`).
    """
    prim = snap.primary
    if prim is None:
        return False, "no primary window returned"

    if prim.used_percent > 0:
        return True, f"usedPercent={prim.used_percent}%"

    window_sec = prim.window_duration_mins * 60
    if prim.resets_at is not None:
        remaining = prim.resets_at - now_ts
        # An unstarted floating window always has resetsAt >= now + window_sec (~300.0 min).
        # Once started (even at 0% used), resetsAt freezes and remaining drops below window_sec.
        if remaining < (window_sec - 15):
            return True, f"usedPercent=0% but resetsAt frozen ({round(remaining / 60, 1)}m left)"

        # If we just pinged this account within the last 5 minutes and our recorded reset_at is still in future,
        # avoid double-pinging while remaining is still ~298-300 min.
        if (
            st.last_ping_at is not None
            and (now_ts - st.last_ping_at) < 300
            and st.primary_reset_at is not None
            and st.primary_reset_at > now_ts
        ):
            return True, "recently pinged (<5m ago), treating window as active"

    return False, "usedPercent=0% and resetsAt is floating (~full window)"


def _apply_snapshot_to_state(st: AccountState, snap: RateLimitSnapshot, now_ts: float, active: bool) -> None:
    st.last_probe_at = now_ts
    st.window_active = active
    if snap.primary:
        st.primary_used_percent = snap.primary.used_percent
        st.primary_reset_at = snap.primary.resets_at
    if snap.secondary:
        st.secondary_used_percent = snap.secondary.used_percent
        st.secondary_reset_at = snap.secondary.resets_at


def _handle_auth_failure(cfg: AppConfig, acc: SwitcherAccount, st: AccountState, err: str) -> None:
    st.status = "paused_auth"
    st.paused = True
    st.error_count += 1
    st.last_error = err
    st.next_check_at = None
    logger.warning(
        "AUTH REQUIRED for %s (%s): pausing account. Please re-login in Codex Switcher, then run 'resume'. Error: %s",
        acc.label,
        acc.id[:8],
        err,
    )
    send_toast(
        cfg,
        f"Codex Warmup: требуется вход ({acc.label})",
        "Авторизация истекла или требует проверки. Аккаунт поставлен на паузу.",
        is_error=True,
    )


def _handle_transient_failure(acc: SwitcherAccount, st: AccountState, now_ts: float, err: str) -> float:
    st.status = "error_backoff"
    st.error_count += 1
    st.last_error = err
    backoff = _compute_backoff_sec(st.error_count)
    st.next_check_at = now_ts + backoff
    logger.warning(
        "Transient error for %s (%s) [errors=%d]: %s. Next retry in %ds.",
        acc.label,
        acc.id[:8],
        st.error_count,
        err,
        backoff,
    )
    return st.next_check_at


def _filter_accounts(accounts: list[SwitcherAccount], account_filter: str | None) -> list[SwitcherAccount]:
    if not account_filter:
        return accounts
    f = account_filter.strip().lower()
    matched = [
        a
        for a in accounts
        if f in a.id.lower() or f in a.email.lower() or f in a.masked_email.lower() or f in a.label.lower()
    ]
    return matched


def run_cycle(
    cfg: AppConfig,
    store: StateStore,
    *,
    force: bool = False,
    dry_run: bool = False,
    account_filter: str | None = None,
    wait_network: bool = False,
    startup_delay: bool = False,
) -> list[AccountActionReport]:
    """Run one check/warmup cycle across accounts.

    - When `force=False` (used by `tick` / `daemon`), accounts whose `next_check_at > now`
      are skipped locally without ANY network request.
    - When `force=True` (used by `run-now`), all matching enabled accounts are probed now.
    - When `dry_run=True`, rate limits are probed (read-only) and planned actions are reported
      without sending any message or mutating state.json.
    """
    now_ts = time.time()
    accounts = _filter_accounts(load_accounts(cfg), account_filter)
    reports: list[AccountActionReport] = []

    if not accounts:
        logger.warning("No matching accounts found (filter=%r).", account_filter)
        return reports

    # Step 1: Decide which accounts actually need network work right now
    due_accounts: list[tuple[SwitcherAccount, AccountState]] = []
    for acc in accounts:
        st = store.get(acc.id, acc.label)
        if not acc.enabled:
            if not dry_run:
                st.status = "disabled"
            reports.append(AccountActionReport(acc.id, acc.label, "skip_disabled", "disabled in config"))
            continue

        if st.paused or st.status == "paused_auth":
            reports.append(
                AccountActionReport(
                    acc.id,
                    acc.label,
                    "skip_paused",
                    f"paused ({st.last_error or 're-login required'})",
                    window_active=st.window_active,
                    primary_used_percent=st.primary_used_percent,
                    primary_reset_at=st.primary_reset_at,
                    secondary_used_percent=st.secondary_used_percent,
                )
            )
            continue

        if not force and st.next_check_at is not None and st.next_check_at > now_ts:
            mins_left = round((st.next_check_at - now_ts) / 60, 1)
            reports.append(
                AccountActionReport(
                    acc.id,
                    acc.label,
                    "skip_not_due",
                    f"next check in {mins_left} min",
                    window_active=st.window_active,
                    primary_used_percent=st.primary_used_percent,
                    primary_reset_at=st.primary_reset_at,
                    secondary_used_percent=st.secondary_used_percent,
                    next_check_at=st.next_check_at,
                )
            )
            continue

        due_accounts.append((acc, st))

    if not due_accounts:
        logger.debug("No accounts due for check right now.")
        return reports

    # Step 2: Wait for internet if needed (only when we actually have due accounts)
    if wait_network:
        if not wait_for_internet(
            cfg.network_check_timeout_sec,
            initial_delay_sec=cfg.startup_delay_sec if startup_delay else 0,
        ):
            for acc, st in due_accounts:
                reports.append(AccountActionReport(acc.id, acc.label, "error", "no internet connection"))
            return reports
    elif not check_internet():
        logger.warning("Internet appears offline; deferring %d due account(s).", len(due_accounts))
        for acc, st in due_accounts:
            if not dry_run:
                _handle_transient_failure(acc, st, now_ts, "offline / network unreachable")
            reports.append(AccountActionReport(acc.id, acc.label, "error", "offline / network unreachable"))
        if not dry_run:
            store.save()
        return reports

    codex_exe = find_codex_exe(cfg.codex_exe)
    quiet = is_quiet_hours(cfg)
    warmed_labels: list[str] = []

    for acc, st in due_accounts:
        now_ts = time.time()
        logger.info("Probing rate limits for %s (%s)...", acc.label, acc.id[:8])
        snap = probe_rate_limits(cfg, codex_exe, acc)

        if not snap.ok:
            err = snap.error_message or "unknown probe error"
            if dry_run:
                reports.append(AccountActionReport(acc.id, acc.label, "error", f"probe failed: {err}"))
            elif snap.auth_error:
                _handle_auth_failure(cfg, acc, st, err)
                reports.append(AccountActionReport(acc.id, acc.label, "skip_paused", f"auth error: {err}"))
            else:
                nxt = _handle_transient_failure(acc, st, now_ts, err)
                reports.append(AccountActionReport(acc.id, acc.label, "error", err, next_check_at=nxt))
            continue

        # Weekly limit exhausted or above configured safety threshold?
        weekly_limit_threshold = min(100, max(50, int(getattr(cfg, "skip_if_weekly_used_over", 100))))
        if snap.secondary and snap.secondary.used_percent >= weekly_limit_threshold:
            sec_reset = snap.secondary.resets_at
            nxt = _compute_post_reset_check(cfg, sec_reset) if sec_reset else (now_ts + 3600)
            if not dry_run:
                _apply_snapshot_to_state(st, snap, now_ts, active=False)
                st.status = "weekly_exhausted"
                st.error_count = 0
                st.last_error = None
                st.next_check_at = nxt
            logger.info(
                "Skipping %s: weekly limit %d%% >= threshold %d%%.",
                acc.label,
                snap.secondary.used_percent,
                weekly_limit_threshold,
            )
            reports.append(
                AccountActionReport(
                    acc.id,
                    acc.label,
                    "skip_weekly",
                    f"weekly limit {snap.secondary.used_percent}% (>= {weekly_limit_threshold}%)",
                    window_active=False,
                    primary_used_percent=snap.primary.used_percent if snap.primary else None,
                    primary_reset_at=snap.primary.resets_at if snap.primary else None,
                    secondary_used_percent=snap.secondary.used_percent,
                    next_check_at=nxt,
                )
            )
            continue

        active, reason = is_primary_window_active(snap, st, now_ts)
        if active:
            prim_reset = snap.primary.resets_at if snap.primary else None
            nxt = _compute_post_reset_check(cfg, prim_reset) if prim_reset else (now_ts + cfg.rate_limit_recheck_sec)
            if not dry_run:
                _apply_snapshot_to_state(st, snap, now_ts, active=True)
                st.status = "ok"
                st.error_count = 0
                st.last_error = None
                st.next_check_at = nxt
            logger.info("Account %s already has active 5h window (%s).", acc.label, reason)
            reports.append(
                AccountActionReport(
                    acc.id,
                    acc.label,
                    "skip_active",
                    f"5h window already active ({reason})",
                    window_active=True,
                    primary_used_percent=snap.primary.used_percent if snap.primary else None,
                    primary_reset_at=prim_reset,
                    secondary_used_percent=snap.secondary.used_percent if snap.secondary else None,
                    next_check_at=nxt,
                )
            )
            continue

        # Window is NOT active! Check quiet hours before pinging
        if quiet:
            nxt = _next_quiet_end_timestamp(cfg)
            if not dry_run:
                _apply_snapshot_to_state(st, snap, now_ts, active=False)
                st.status = "ok"
                st.next_check_at = nxt
            logger.info("Skipping warmup for %s due to quiet hours.", acc.label)
            reports.append(
                AccountActionReport(
                    acc.id,
                    acc.label,
                    "skip_quiet",
                    f"quiet hours active ({cfg.quiet_hours.start}-{cfg.quiet_hours.end})",
                    window_active=False,
                    primary_used_percent=snap.primary.used_percent if snap.primary else None,
                    primary_reset_at=snap.primary.resets_at if snap.primary else None,
                    secondary_used_percent=snap.secondary.used_percent if snap.secondary else None,
                    next_check_at=nxt,
                )
            )
            continue

        if dry_run:
            reports.append(
                AccountActionReport(
                    acc.id,
                    acc.label,
                    "dry_run_ping",
                    f"WOULD SEND '{cfg.ping_text}' via model={cfg.model} effort={cfg.reasoning_effort} ({reason})",
                    window_active=False,
                    primary_used_percent=snap.primary.used_percent if snap.primary else None,
                    primary_reset_at=snap.primary.resets_at if snap.primary else None,
                    secondary_used_percent=snap.secondary.used_percent if snap.secondary else None,
                )
            )
            continue

        # Send minimal ephemeral warmup ping!
        logger.info(
            "Warming up %s (%s) with model=%s effort=%s...",
            acc.label,
            acc.id[:8],
            cfg.model,
            cfg.reasoning_effort,
        )
        ping_res = send_warmup_ping(cfg, codex_exe, acc)
        if not ping_res.ok:
            err = ping_res.error_message or "unknown ping error"
            if ping_res.auth_error:
                _handle_auth_failure(cfg, acc, st, err)
                reports.append(AccountActionReport(acc.id, acc.label, "skip_paused", f"auth error: {err}"))
            else:
                nxt = _handle_transient_failure(acc, st, time.time(), err)
                reports.append(AccountActionReport(acc.id, acc.label, "error", f"ping failed: {err}", next_check_at=nxt))
            continue

        # Re-probe after short pause to verify 5h window started & capture exact reset_at
        ping_ts = time.time()
        time.sleep(3)
        post_snap = probe_rate_limits(cfg, codex_exe, acc)
        post_now = time.time()

        st.last_ping_at = ping_ts
        st.last_ping_model = cfg.model
        st.error_count = 0
        st.last_error = None
        st.status = "ok"

        if post_snap.ok and post_snap.primary:
            post_used = post_snap.primary.used_percent
            post_reset = post_snap.primary.resets_at
            _apply_snapshot_to_state(st, post_snap, post_now, active=True)
            # If server returned reset_at, schedule next check right after reset_at + buffer + jitter
            if post_reset is not None:
                st.next_check_at = _compute_post_reset_check(cfg, post_reset)
            else:
                st.next_check_at = ping_ts + 5 * 3600 + cfg.post_reset_buffer_sec
            detail = (
                f"ping ok in {ping_res.duration_sec}s; post-probe primary used={post_used}%, "
                f"resetsAt={post_reset}"
            )
        else:
            st.window_active = True
            st.primary_reset_at = int(ping_ts + 5 * 3600)
            st.next_check_at = _compute_post_reset_check(cfg, st.primary_reset_at)
            detail = f"ping ok in {ping_res.duration_sec}s (post-probe unavailable; estimated +5h)"

        logger.info("Warmup succeeded for %s: %s", acc.label, detail)
        warmed_labels.append(acc.label)
        reports.append(
            AccountActionReport(
                acc.id,
                acc.label,
                "pinged",
                detail,
                window_active=True,
                primary_used_percent=st.primary_used_percent,
                primary_reset_at=st.primary_reset_at,
                secondary_used_percent=st.secondary_used_percent,
                next_check_at=st.next_check_at,
            )
        )

    if not dry_run:
        # Optional auto-switch to best account when active account is running low on 5h quota
        if cfg.auto_switch_on_low_quota and len(accounts) > 1:
            active_acc = next((a for a in accounts if a.is_active_in_switcher), None)
            if active_acc:
                act_st = store.get(active_acc.id, active_acc.label)
                act_used = act_st.primary_used_percent
                if act_used is not None and (100 - act_used) < cfg.auto_switch_threshold_percent:
                    best = None
                    best_rem = 100 - act_used
                    for cand in accounts:
                        if cand.id == active_acc.id or not cand.enabled:
                            continue
                        cst = store.get(cand.id, cand.label)
                        if cst.paused or (cst.secondary_used_percent is not None and cst.secondary_used_percent >= 100):
                            continue
                        crem = 100 - (cst.primary_used_percent if cst.primary_used_percent is not None else 100)
                        if crem > best_rem + 10:
                            best_rem = crem
                            best = cand
                    if best is not None:
                        ok, sw_msg = switch_active_account(
                            cfg,
                            best,
                            restart_desktop=cfg.restart_codex_on_switch,
                            codex_exe=codex_exe,
                        )
                        if ok:
                            logger.info("Auto-switched active account on low quota: %s", sw_msg)
                            send_toast(cfg, "Codex Warmup: автопереключение", sw_msg, is_error=False)

        store.save()
        if warmed_labels:
            send_toast(
                cfg,
                "Codex Warmup: 5ч окно запущено",
                f"Прогреты аккаунты: {', '.join(warmed_labels)}",
                is_error=False,
            )

    return reports
