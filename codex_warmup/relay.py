"""Night-coding chat relay: switch accounts and continue an existing Codex thread automatically."""

from __future__ import annotations

import ctypes
import datetime
import json
import logging
import os
import pathlib
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable

if os.name == "nt":
    import msvcrt

from .codex_client import CREATE_NO_WINDOW, find_codex_exe, probe_rate_limits
from .config import AppConfig
from .notify import send_toast
from .security import redact_text
from .switcher import (
    SwitcherAccount,
    is_codex_desktop_running,
    load_accounts,
    start_codex_desktop,
    stop_codex_desktop,
    switch_active_account,
    sync_refreshed_tokens,
)

logger = logging.getLogger("codex_warmup.relay")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set_keep_awake(enable: bool) -> None:
    """Prevent Windows from sleeping while overnight coding relay is active."""
    if os.name != "nt":
        return
    try:
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if enable else ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def is_thread_locked(thread_id: str) -> bool:
    """Check if another process (e.g., Codex Desktop app-server) holds the writer lock for thread_id."""
    lock_file = pathlib.Path.home() / ".codex" / "thread-writer-locks" / f"{thread_id}.lock"
    if not lock_file.exists():
        return False
    if os.name != "nt":
        return False
    try:
        with open(lock_file, "r+b") as f:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                return False
            except OSError:
                return True
    except OSError:
        return True


def get_thread_cwd(thread_id: str) -> str | None:
    """Read the saved working directory (cwd) of a thread from state_5.sqlite."""
    db_path = pathlib.Path.home() / ".codex" / "state_5.sqlite"
    if not db_path.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        cur = con.cursor()
        row = cur.execute("SELECT cwd FROM threads WHERE id = ?", (thread_id,)).fetchone()
        con.close()
        if row and row[0]:
            cleaned = str(row[0]).replace("\\\\?\\", "")
            if pathlib.Path(cleaned).exists():
                return cleaned
        return None
    except Exception:
        return None


@dataclass
class CodexThreadInfo:
    id: str
    title: str
    cwd: str
    updated_at: int
    model: str | None = None
    reasoning_effort: str | None = None

    def to_dict(self) -> dict:
        clean_title = " ".join((self.title or "Без названия").split())
        if len(clean_title) > 72:
            clean_title = clean_title[:69] + "..."
        folder = pathlib.Path(self.cwd.replace("\\\\?\\", "")).name if self.cwd else ""
        ts = datetime.datetime.fromtimestamp(self.updated_at).strftime("%d.%m %H:%M") if self.updated_at else ""
        return {
            "id": self.id,
            "short_id": self.id[:8],
            "title": clean_title,
            "folder": folder,
            "updated_str": ts,
            "updated_at": self.updated_at,
            "model": self.model or "",
            "effort": self.reasoning_effort or "",
        }


@dataclass
class RelayConfig:
    thread_id: str
    prompt: str = "продолжай"
    trigger_mode: str = "smart"  # "smart" (wait idle/limit) | "interval" (every N minutes)
    account_ids: list[str] | None = None  # ordered list of switcher account IDs
    initial_delay_min: int = 0
    interval_min: int = 45  # used in "interval" mode
    check_interval_sec: int = 60  # retry pause in "smart" mode
    idle_threshold_sec: int = 90
    max_primary_percent: int = 95
    max_cycles: int = 8
    model_override: str = ""
    effort_override: str = ""
    auto_review: bool = True
    stop_at_hhmm: str = "08:00"
    keep_awake: bool = True
    auto_close_codex: bool = True  # temporarily close Codex Desktop to release thread-writer lock, reopen when done
    turn_timeout_sec: int = 18000  # up to 5 hours for persistent reasoning turns


def list_codex_threads(limit: int = 40) -> list[CodexThreadInfo]:
    """Read recent non-archived threads from ~/.codex/state_5.sqlite (read-only)."""
    db_path = pathlib.Path.home() / ".codex" / "state_5.sqlite"
    if not db_path.exists():
        return []
    threads: list[CodexThreadInfo] = []
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        cur = con.cursor()
        rows = cur.execute(
            """
            SELECT id, COALESCE(NULLIF(name, ''), title, preview, 'Без названия'), cwd, updated_at, model, reasoning_effort
            FROM threads
            WHERE COALESCE(archived, 0) = 0
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        con.close()
        for r in rows:
            threads.append(
                CodexThreadInfo(
                    id=str(r[0]),
                    title=str(r[1] or ""),
                    cwd=str(r[2] or ""),
                    updated_at=int(r[3] or 0),
                    model=r[4],
                    reasoning_effort=r[5],
                )
            )
    except Exception as exc:
        logger.warning("Failed to list threads from state_5.sqlite: %s", exc)
    return threads


def get_thread_updated_at(thread_id: str) -> int | None:
    db_path = pathlib.Path.home() / ".codex" / "state_5.sqlite"
    if not db_path.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        cur = con.cursor()
        row = cur.execute("SELECT updated_at FROM threads WHERE id = ?", (thread_id,)).fetchone()
        con.close()
        return int(row[0]) if row and row[0] is not None else None
    except Exception:
        return None


def _compute_stop_timestamp(stop_at_hhmm: str, started_at: datetime.datetime) -> float | None:
    if not stop_at_hhmm or ":" not in stop_at_hhmm:
        return None
    try:
        h, m = [int(x) for x in stop_at_hhmm.strip().split(":", 1)]
        target = started_at.replace(hour=h, minute=m, second=0, microsecond=0)
        if target <= started_at:
            target += datetime.timedelta(days=1)
        return target.timestamp()
    except Exception:
        return None


def _past_stop_time(stop_at_hhmm: str, started_at: datetime.datetime) -> bool:
    ts = _compute_stop_timestamp(stop_at_hhmm, started_at)
    return ts is not None and time.time() >= ts


def _pick_next_available_account(
    cfg: AppConfig,
    codex_exe: str,
    candidates: list[SwitcherAccount],
    last_account_id: str | None,
    max_primary_percent: int,
    log_cb: Callable[[str], None],
) -> tuple[SwitcherAccount | None, int | None]:
    """Pick the next account with free 5h & 7d quota, or return (None, earliest_reset_at)."""
    if not candidates:
        return None, None

    ordered = list(candidates)
    if last_account_id:
        ids = [a.id for a in ordered]
        if last_account_id in ids:
            idx = ids.index(last_account_id)
            ordered = ordered[idx + 1 :] + ordered[: idx + 1]

    earliest_reset: int | None = None
    now_ts = int(time.time())

    for acc in ordered:
        snap = probe_rate_limits(cfg, codex_exe, acc)
        if not snap.ok:
            log_cb(f"Пропуск {acc.label}: ошибка проверки лимитов ({snap.error_message})")
            continue
        p_used = snap.primary.used_percent if snap.primary else 0
        s_used = snap.secondary.used_percent if snap.secondary else 0
        p_rem = max(0, 100 - p_used)
        s_rem = max(0, 100 - s_used)

        if s_used >= 100:
            sec_reset = snap.secondary.resets_at if snap.secondary else None
            log_cb(f"Пропуск {acc.label}: недельный лимит исчерпан (0% осталось).")
            if sec_reset and sec_reset > now_ts:
                earliest_reset = sec_reset if earliest_reset is None else min(earliest_reset, sec_reset)
            continue

        if p_used >= max_primary_percent:
            prim_reset = snap.primary.resets_at if snap.primary else None
            reset_str = (
                datetime.datetime.fromtimestamp(prim_reset).strftime("%H:%M:%S")
                if prim_reset
                else "неизвестно"
            )
            log_cb(f"Пропуск {acc.label}: 5ч лимит почти пуст ({p_rem}% осталось, сброс в {reset_str}).")
            if prim_reset and prim_reset > now_ts:
                earliest_reset = prim_reset if earliest_reset is None else min(earliest_reset, prim_reset)
            continue

        log_cb(f"Выбран аккаунт {acc.label} (осталось 5ч: {p_rem}%, 7д: {s_rem}%).")
        return acc, None

    return None, earliest_reset


class RelayRunner:
    """Background runner for overnight cross-account chat continuation."""

    def __init__(
        self,
        cfg: AppConfig,
        relay_cfg: RelayConfig,
        on_log: Callable[[str], None],
        on_state: Callable[[dict], None],
    ) -> None:
        self.cfg = cfg
        self.relay_cfg = relay_cfg
        self.on_log = on_log
        self.on_state = on_state
        self._stop_event = threading.Event()
        self._current_proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self.logs: list[str] = []
        self.status_dict: dict = {
            "running": False,
            "text": "Остановлено",
            "cycle": 0,
            "max_cycles": relay_cfg.max_cycles,
            "active_account": "",
        }

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        proc = self._current_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        self._log("Остановка эстафеты по команде пользователя.")

    def _emit_state(self, running: bool, text: str, cycle: int = 0, active_account: str = "") -> None:
        self.status_dict = {
            "running": running,
            "text": text,
            "cycle": cycle,
            "max_cycles": self.relay_cfg.max_cycles,
            "active_account": active_account,
        }
        try:
            self.on_state(self.status_dict)
        except Exception:
            pass

    def _log(self, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        safe = redact_text(msg)
        line = f"[{ts}] {safe}"
        self.logs.append(line)
        if len(self.logs) > 500:
            self.logs = self.logs[-350:]
        logger.info("[RELAY] %s", safe)
        try:
            self.on_log(line)
        except Exception:
            pass

    def _sleep_interruptible(self, seconds: int) -> bool:
        end = time.monotonic() + max(0, seconds)
        while time.monotonic() < end:
            if self._stop_event.is_set():
                return False
            time.sleep(min(1.0, end - time.monotonic()))
        return True

    def _wait_for_thread_idle(self) -> bool:
        threshold = max(10, self.relay_cfg.idle_threshold_sec)
        while not self._stop_event.is_set():
            upd = get_thread_updated_at(self.relay_cfg.thread_id)
            if upd is None:
                return True
            age = int(time.time()) - upd
            if age >= threshold:
                return True
            wait_left = max(5, min(30, threshold - age))
            self._emit_state(True, f"Чат ещё работает в Codex — жду завершения ({age}с тишины)...", 0, "")
            self._log(f"Чат ещё активен (обновлялся {age}с назад). Жду {wait_left}с...")
            if not self._sleep_interruptible(wait_left):
                return False
        return False

    def _ensure_thread_unlocked(self) -> tuple[bool, bool]:
        """Ensure no other process (like Codex Desktop) holds the writer lock on the target thread.

        Returns (unlocked_ok, did_close_desktop).
        """
        if not is_thread_locked(self.relay_cfg.thread_id):
            return True, False

        if not self.relay_cfg.auto_close_codex:
            self._log(
                "Чат заблокирован открытым Codex Desktop (active writer). "
                "Закройте Codex Desktop вручную или включите авто-закрытие Codex Desktop в параметрах эстафеты."
            )
            return False, False

        if not is_codex_desktop_running():
            self._log("Файл блокировки чата занят другим процессом; жду освобождения...")
            for _ in range(10):
                if not is_thread_locked(self.relay_cfg.thread_id):
                    return True, False
                if not self._sleep_interruptible(2):
                    return False, False
            return False, False

        self._log(
            "Чат удерживается открытым Codex Desktop (thread-writer-lock). "
            "Временно закрываю Codex Desktop для переключения аккаунта и продолжения чата "
            "(открою обратно автоматически после завершения эстафеты)..."
        )
        ok, msg = stop_codex_desktop(wait_timeout_sec=10.0)
        if not ok:
            self._log(f"Не удалось закрыть Codex Desktop: {msg}")
            return False, False

        # Wait up to 8s for OS handles on .lock file to finish releasing
        for _ in range(16):
            if not is_thread_locked(self.relay_cfg.thread_id):
                self._log("Блокировка чата освобождена — передаю управление эстафете.")
                return True, True
            time.sleep(0.5)

        self._log("После закрытия Codex Desktop блокировка чата всё ещё занята.")
        return False, True

    def _run_resume_turn(self, codex_exe: str, account: SwitcherAccount) -> tuple[bool, bool, str]:
        """Run `codex exec resume <thread_id> <prompt>`.

        Returns (ok, is_lock_conflict, summary_text).
        """
        cmd = [
            codex_exe,
            "exec",
            "resume",
            "--skip-git-repo-check",
            "--json",
        ]
        if self.relay_cfg.auto_review:
            cmd.extend(["--approvals-reviewer", "auto-review"])
        if self.relay_cfg.model_override:
            cmd.extend(["--model", self.relay_cfg.model_override])
        if self.relay_cfg.effort_override:
            cmd.extend(["--effort", self.relay_cfg.effort_override])

        cmd.append(self.relay_cfg.thread_id)
        cmd.append(self.relay_cfg.prompt)

        thread_cwd = get_thread_cwd(self.relay_cfg.thread_id)
        self._log(f"Отправляю в чат {self.relay_cfg.thread_id[:8]} от {account.label}: «{self.relay_cfg.prompt}»")
        started = time.monotonic()

        proc = subprocess.Popen(
            cmd,
            cwd=thread_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        self._current_proc = proc

        errors: list[str] = []
        last_msg = ""
        tool_count = 0

        try:
            assert proc.stdout is not None
            deadline = started + max(60, self.relay_cfg.turn_timeout_sec)
            while True:
                if self._stop_event.is_set():
                    proc.terminate()
                    return False, False, "остановлено пользователем"
                if time.monotonic() > deadline:
                    proc.terminate()
                    return False, False, f"таймаут хода ({round(self.relay_cfg.turn_timeout_sec / 60)} мин)"
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.2)
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ev_type = str(ev.get("type") or "")
                if ev_type == "turn.started":
                    self._log(f"  ↳ {account.label}: ход стартовал, агент приступил к работе...")
                elif ev_type in ("error", "turn.failed"):
                    m = ev.get("message") or (ev.get("error") or {}).get("message") or str(ev)
                    errors.append(str(m))
                elif ev_type == "item.completed":
                    item = ev.get("item") or {}
                    itype = str(item.get("type") or "")
                    if itype in ("agent_message", "message"):
                        txt = (item.get("text") or "").strip()
                        if txt:
                            last_msg = txt[:180].replace("\n", " ")
                            self._log(f"  ↳ {account.label}: {last_msg}")
                    elif itype in ("command_execution", "mcp_tool_call", "file_change"):
                        tool_count += 1
                        if tool_count == 1 or tool_count % 5 == 0:
                            self._log(f"  ↳ {account.label}: выполнено действий: {tool_count}...")

            rc = proc.wait(timeout=15)
            stderr_tail = (proc.stderr.read() if proc.stderr else "").strip()[-400:]
        finally:
            self._current_proc = None
            auth_file = pathlib.Path(self.cfg.codex_auth_file)
            if auth_file.exists():
                try:
                    sync_refreshed_tokens(self.cfg, account, json.loads(auth_file.read_text(encoding="utf-8")))
                except Exception:
                    pass

        dur_min = round((time.monotonic() - started) / 60, 1)
        if rc == 0 and not errors:
            summary = f"ход завершён за {dur_min} мин (действий: {tool_count})" + (
                f" | ответ: {last_msg}" if last_msg else ""
            )
            return True, False, summary

        err_text = redact_text(" | ".join(errors) or stderr_tail or f"exit code {rc}")
        is_lock = "already has an active writer" in err_text.lower() or "thread-store conflict" in err_text.lower()
        return False, is_lock, f"ошибка/лимит за {dur_min} мин: {err_text}"

    def _run_loop(self) -> None:
        started_dt = datetime.datetime.now()
        closed_desktop_for_relay = False
        codex_exe: str | None = None

        if self.relay_cfg.keep_awake:
            _set_keep_awake(True)
            self._log("Защита от сна Windows включена на время эстафеты.")
        self._emit_state(True, "Запуск эстафеты...", 0, "")

        try:
            codex_exe = find_codex_exe(self.cfg.codex_exe)
            all_accounts = load_accounts(self.cfg)
            by_id = {a.id: a for a in all_accounts}

            if self.relay_cfg.account_ids:
                candidates = [by_id[aid] for aid in self.relay_cfg.account_ids if aid in by_id]
            else:
                candidates = [a for a in all_accounts if a.enabled]

            if not candidates:
                self._log("Нет выбранных аккаунтов для эстафеты!")
                self._emit_state(False, "Нет аккаунтов", 0, "")
                return

            if self.relay_cfg.initial_delay_min > 0:
                self._emit_state(True, f"Старт через {self.relay_cfg.initial_delay_min} мин...", 0, "")
                self._log(f"Ожидание стартовой задержки {self.relay_cfg.initial_delay_min} мин...")
                if not self._sleep_interruptible(self.relay_cfg.initial_delay_min * 60):
                    return

            last_acc_id = next((a.id for a in candidates if a.is_active_in_switcher), None)

            cycle = 0
            lock_retry_count = 0
            while cycle < self.relay_cfg.max_cycles:
                if self._stop_event.is_set():
                    break
                if _past_stop_time(self.relay_cfg.stop_at_hhmm, started_dt):
                    self._log(f"Наступило время остановки ({self.relay_cfg.stop_at_hhmm}). Завершаю.")
                    break

                self._emit_state(True, f"Проверка чата и лимитов (ход {cycle + 1}/{self.relay_cfg.max_cycles})...", cycle, "")

                if not self._wait_for_thread_idle():
                    break

                # Reload fresh account tokens before probing
                fresh_map = {a.id: a for a in load_accounts(self.cfg)}
                candidates = [fresh_map.get(c.id, c) for c in candidates]

                chosen, earliest_reset = _pick_next_available_account(
                    self.cfg,
                    codex_exe,
                    candidates,
                    last_acc_id,
                    self.relay_cfg.max_primary_percent,
                    self._log,
                )
                if chosen is None:
                    now_ts = int(time.time())
                    stop_ts = _compute_stop_timestamp(self.relay_cfg.stop_at_hhmm, started_dt)
                    if earliest_reset and earliest_reset > now_ts:
                        reset_dt = datetime.datetime.fromtimestamp(earliest_reset).strftime("%H:%M:%S")
                        if stop_ts is not None and earliest_reset >= stop_ts:
                            self._log(
                                f"Ближайший сброс лимита только в {reset_dt} — позже времени остановки "
                                f"({self.relay_cfg.stop_at_hhmm}). До остановки лимиты не восстановятся, "
                                f"завершаю эстафету (ПК в сон не переводится)."
                            )
                            break
                        wait_to_reset = (earliest_reset - now_ts) + 35
                        sleep_s = min(600, max(30, wait_to_reset))
                        rem_min = max(1, round((earliest_reset - now_ts) / 60))
                        self._emit_state(
                            True,
                            f"Все на лимите • жду сброс в {reset_dt} (~{rem_min} мин)",
                            cycle,
                            "",
                        )
                        self._log(
                            f"Все аккаунты на лимите. Ближайший сброс в {reset_dt} (~{rem_min} мин). "
                            f"Жду {round(sleep_s / 60, 1)} мин до следующей проверки (счётчик ходов не тратится)..."
                        )
                    else:
                        sleep_s = max(60, self.relay_cfg.check_interval_sec)
                        self._emit_state(True, "Все аккаунты на лимите, ожидание...", cycle, "")
                        self._log(f"Все аккаунты на лимите. Повторная проверка через {sleep_s}с...")

                    if not self._sleep_interruptible(sleep_s):
                        break
                    continue

                # Release Codex Desktop writer lock on the idle thread BEFORE switching & resuming
                unlocked, did_close = self._ensure_thread_unlocked()
                if did_close:
                    closed_desktop_for_relay = True
                if not unlocked:
                    lock_retry_count += 1
                    self._emit_state(True, "Ожидание освобождения чата (закрыть Codex Desktop)...", cycle, "")
                    if not self._sleep_interruptible(30):
                        break
                    continue
                lock_retry_count = 0

                # Switch active account WITHOUT reopening Codex Desktop (reopening would re-lock the thread!)
                switch_active_account(self.cfg, chosen, restart_desktop=False)
                last_acc_id = chosen.id

                cycle += 1
                self._log(f"═══ Ход {cycle}/{self.relay_cfg.max_cycles} ({self.relay_cfg.trigger_mode}) • {chosen.label} ═══")
                self._emit_state(True, f"Ход {cycle}/{self.relay_cfg.max_cycles}: кодит {chosen.label}...", cycle, chosen.label)

                if self.cfg.notifications.on_relay:
                    send_toast(
                        self.cfg,
                        f"Эстафета #{cycle}: {chosen.label}",
                        f"Продолжаю чат {self.relay_cfg.thread_id[:8]}...",
                        is_error=False,
                    )

                ok, is_lock_conflict, detail = self._run_resume_turn(codex_exe, chosen)
                self._log(f"Результат ({chosen.label}): {detail}")

                if is_lock_conflict:
                    # Do not burn a cycle on transient writer-lock conflict!
                    cycle -= 1
                    lock_retry_count += 1
                    self._log("Конфликт блокировки чата — счётчик ходов не списан, повторяю через 15с...")
                    if not self._sleep_interruptible(15):
                        break
                    continue

                if self._stop_event.is_set():
                    break

                if cycle < self.relay_cfg.max_cycles:
                    pause_s = (
                        max(60, self.relay_cfg.interval_min * 60)
                        if self.relay_cfg.trigger_mode == "interval"
                        else max(15, self.relay_cfg.check_interval_sec)
                    )
                    self._emit_state(True, f"Пауза {round(pause_s/60, 1)} мин до хода {cycle + 1}...", cycle, chosen.label)
                    self._log(f"Ожидание {pause_s}с до следующего хода...")
                    if not self._sleep_interruptible(pause_s):
                        break

            if self.cfg.notifications.on_relay:
                send_toast(
                    self.cfg,
                    "Codex Warmup: эстафета завершена",
                    f"Чат {self.relay_cfg.thread_id[:8]} обработан.",
                    is_error=False,
                )
            self._log("Эстафета завершена.")
        except Exception as exc:
            self._log(f"Критическая ошибка эстафеты: {exc}")
        finally:
            if closed_desktop_for_relay:
                self._log("Открываю Codex Desktop обратно на актуальном аккаунте...")
                ok_r, msg_r = start_codex_desktop(codex_exe)
                self._log(f"Codex Desktop: {msg_r}")
            if self.relay_cfg.keep_awake and not self.cfg.keep_pc_awake:
                _set_keep_awake(False)
            self._emit_state(False, "Остановлено", 0, "")
