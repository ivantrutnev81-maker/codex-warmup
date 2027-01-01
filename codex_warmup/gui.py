"""Modern WebView2 desktop GUI (pywebview) + Windows system tray (pystray) for Codex Warmup."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import pathlib
import subprocess
import sys
import threading
import time
from typing import Any

from . import __version__
from .autostart import get_autostart_status, install_autostart, uninstall_autostart
from .chat import (
    ChatRunner,
    ChatSendRequest,
    archive_chat_thread,
    delete_chat_thread,
    get_thread_history,
    list_chat_threads,
    make_image_data_url,
    save_uploaded_image,
)
from .codex_client import find_codex_exe, probe_rate_limits
from .config import (
    AccountOverride,
    AppConfig,
    DEFAULT_CONFIG_PATH,
    get_app_dir,
    load_available_models,
    load_config,
    save_config,
)
from .lock import FileLock, LockError
from .relay import RelayConfig, RelayRunner, _set_keep_awake, list_codex_threads
from .scheduler import is_primary_window_active, run_cycle
from .state import StateStore
from .switcher import (
    SwitcherAccount,
    add_account_via_codex_login,
    import_current_codex_auth,
    import_from_codex_switcher,
    load_accounts,
    remove_local_account,
    restart_codex_desktop,
    switch_active_account,
)

logger = logging.getLogger("codex_warmup.gui")


def _resource_path(rel_path: str) -> pathlib.Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        p = pathlib.Path(meipass) / rel_path
        if p.exists():
            return p
    return pathlib.Path(__file__).resolve().parent.parent / rel_path


class WebApi:
    """Python backend API exposed to the WebView2 UI via window.pywebview.api."""

    def __init__(self, config_path: pathlib.Path | None = None) -> None:
        self._config_path = config_path or DEFAULT_CONFIG_PATH
        self._window = None
        self._relay_runner: RelayRunner | None = None
        self._chat_runner = ChatRunner(
            cfg_loader=self._cfg,
            on_event=lambda ev: self._eval_js(f"window._onChatEvent && window._onChatEvent({json.dumps(ev, ensure_ascii=False)})"),
        )
        self._tray_icon = None
        self._force_quit = False
        self._bg_stop = threading.Event()

    def _cfg(self) -> AppConfig:
        return load_config(self._config_path)

    def _eval_js(self, js_code: str) -> None:
        w = self._window
        if w is None:
            return
        try:
            w.evaluate_js(js_code)
        except Exception:
            pass

    def _serialize_account(self, acc: SwitcherAccount, cfg: AppConfig, store: StateStore, live_data: dict | None = None) -> dict[str, Any]:
        st = store.get(acc.id, acc.label)
        ov = cfg.accounts.get(acc.id)
        alias = ov.label if (ov and ov.label) else ""

        if live_data is not None:
            active = live_data["active"]
            p_used = live_data["p_used"]
            p_reset = live_data["p_reset"]
            s_used = live_data["s_used"]
            s_reset = live_data["s_reset"]
            status_code = live_data["status"]
            last_error = live_data.get("error") or st.last_error
        else:
            active = st.window_active
            p_used = st.primary_used_percent
            p_reset = st.primary_reset_at
            s_used = st.secondary_used_percent
            s_reset = st.secondary_reset_at
            status_code = st.status if acc.enabled else "disabled"
            last_error = st.last_error

        return {
            "id": acc.id,
            "short_id": acc.id[:8],
            "email": acc.email,
            "masked_email": acc.masked_email,
            "alias": alias,
            "plan_type": acc.plan_type,
            "source": acc.source,
            "is_active_in_switcher": acc.is_active_in_switcher,
            "enabled": acc.enabled,
            "window_active": active,
            "primary_used_percent": p_used,
            "primary_reset_at": p_reset,
            "secondary_used_percent": s_used,
            "secondary_reset_at": s_reset,
            "next_check_at": st.next_check_at,
            "status": status_code,
            "paused": st.paused,
            "last_error": last_error,
        }

    def get_bootstrap(self) -> dict[str, Any]:
        logger.info("WebView2 UI connected (v%s)", __version__)
        cfg = self._cfg()
        store = StateStore(cfg.state_file)
        auto_en, auto_txt = get_autostart_status()
        try:
            exe = find_codex_exe(cfg.codex_exe)
        except Exception as exc:
            exe = f"не найден ({exc})"

        try:
            accs = [self._serialize_account(a, cfg, store) for a in load_accounts(cfg)]
        except Exception:
            accs = []

        return {
            "version": __version__,
            "config": cfg.to_dict(),
            "models": load_available_models(),
            "codex_exe": exe,
            "autostart": {"enabled": auto_en, "text": auto_txt},
            "accounts": accs,
            "relay_state": self._relay_runner.status_dict if self._relay_runner else {"running": False, "text": "Остановлено"},
            "chat_state": self._chat_runner.status_dict(),
            "home_dir": str(pathlib.Path.home()),
        }

    def get_accounts(self, live: bool = True) -> dict[str, Any]:
        cfg = self._cfg()
        store = StateStore(cfg.state_file)
        try:
            accounts = load_accounts(cfg)
        except Exception as exc:
            return {"accounts": [], "error": str(exc)}

        live_map: dict[str, dict] = {}
        if live and accounts:
            try:
                exe = find_codex_exe(cfg.codex_exe)
            except Exception as exc:
                return {
                    "accounts": [self._serialize_account(a, cfg, store) for a in accounts],
                    "error": str(exc),
                }

            now_ts = time.time()

            def _probe_one(acc: SwitcherAccount) -> tuple[str, dict]:
                st = store.get(acc.id, acc.label)
                snap = probe_rate_limits(cfg, exe, acc)
                if snap.ok:
                    active, _ = is_primary_window_active(snap, st, now_ts)
                    w_guard = min(100, max(50, int(cfg.skip_if_weekly_used_over)))
                    if snap.secondary and snap.secondary.used_percent >= w_guard:
                        status_code = "weekly_exhausted"
                    elif st.paused:
                        status_code = "paused_auth"
                    else:
                        status_code = "ok"
                    return acc.id, {
                        "ok": True,
                        "active": active,
                        "p_used": snap.primary.used_percent if snap.primary else None,
                        "p_reset": snap.primary.resets_at if snap.primary else None,
                        "s_used": snap.secondary.used_percent if snap.secondary else None,
                        "s_reset": snap.secondary.resets_at if snap.secondary else None,
                        "status": status_code,
                        "error": None,
                    }
                return acc.id, {
                    "ok": False,
                    "active": False,
                    "p_used": None,
                    "p_reset": None,
                    "s_used": None,
                    "s_reset": None,
                    "status": "auth_error" if snap.auth_error else "probe_error",
                    "error": snap.error_message,
                }

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(accounts))) as pool:
                for aid, data in pool.map(_probe_one, accounts):
                    live_map[aid] = data
                    if data["ok"]:
                        st = store.get(aid)
                        st.window_active = data["active"]
                        st.primary_used_percent = data["p_used"]
                        st.primary_reset_at = data["p_reset"]
                        st.secondary_used_percent = data["s_used"]
                        st.secondary_reset_at = data["s_reset"]
                        st.last_probe_at = now_ts
                        if not st.paused:
                            st.status = data["status"]
            store.save()

        return {
            "accounts": [self._serialize_account(a, cfg, store, live_map.get(a.id)) for a in accounts],
            "error": None,
        }

    def toggle_account(self, account_id: str, enabled: bool) -> dict[str, Any]:
        cfg = self._cfg()
        existing = cfg.accounts.get(account_id)
        cfg.accounts[account_id] = AccountOverride(enabled=bool(enabled), label=existing.label if existing else None)
        save_config(cfg, self._config_path)
        return {"ok": True}

    def set_account_alias(self, account_id: str, alias: str) -> dict[str, Any]:
        cfg = self._cfg()
        existing = cfg.accounts.get(account_id)
        cfg.accounts[account_id] = AccountOverride(
            enabled=existing.enabled if existing else True,
            label=alias or None,
        )
        save_config(cfg, self._config_path)
        return {"ok": True}

    def set_limit_display_mode(self, mode: str) -> dict[str, Any]:
        cfg = self._cfg()
        cfg.limit_display_mode = "used" if mode == "used" else "remaining"
        save_config(cfg, self._config_path)
        return {"ok": True}

    def set_keep_awake(self, enabled: bool) -> dict[str, Any]:
        cfg = self._cfg()
        cfg.keep_pc_awake = bool(enabled)
        cfg.relay_defaults.keep_awake = bool(enabled)
        save_config(cfg, self._config_path)
        _set_keep_awake(cfg.keep_pc_awake)
        msg = "Компьютер не будет переходить в спящий режим" if cfg.keep_pc_awake else "Обычный режим сна Windows восстановлен"
        return {"ok": True, "enabled": cfg.keep_pc_awake, "message": msg}

    def activate_account(self, account_id: str) -> dict[str, Any]:
        cfg = self._cfg()
        try:
            accs = load_accounts(cfg)
            target = next((a for a in accs if a.id == account_id), None)
            if not target:
                return {"ok": False, "message": "Аккаунт не найден."}
            exe = None
            try:
                exe = find_codex_exe(cfg.codex_exe)
            except Exception:
                pass
            ok, msg = switch_active_account(cfg, target, restart_desktop=cfg.restart_codex_on_switch, codex_exe=exe)
            return {"ok": ok, "message": msg}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    def switch_to_best_account(self) -> dict[str, Any]:
        """Probe all enabled accounts and switch active Codex account to the one with most remaining 5h quota."""
        cfg = self._cfg()
        try:
            accs = load_accounts(cfg)
            if not accs:
                return {"ok": False, "message": "Нет доступных аккаунтов."}
            exe = find_codex_exe(cfg.codex_exe)

            def _score(acc: SwitcherAccount):
                snap = probe_rate_limits(cfg, exe, acc)
                if not snap.ok:
                    return (-1, -1, acc)
                s_used = snap.secondary.used_percent if snap.secondary else 0
                if s_used >= 100:
                    return (-1, -1, acc)
                p_rem = max(0, 100 - (snap.primary.used_percent if snap.primary else 0))
                s_rem = max(0, 100 - s_used)
                return (p_rem, s_rem, acc)

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(accs))) as pool:
                scored = list(pool.map(_score, accs))
            scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            best_p, best_s, best_acc = scored[0]
            if best_p < 0:
                return {"ok": False, "message": "Нет свободных аккаунтов с доступным лимитом."}
            if best_acc.is_active_in_switcher:
                return {"ok": True, "message": f"Уже выбран лучший: {best_acc.masked_email} (5ч: {best_p}% ост.)"}
            ok, msg = switch_active_account(cfg, best_acc, restart_desktop=cfg.restart_codex_on_switch, codex_exe=exe)
            return {"ok": ok, "message": f"{msg} (5ч: {best_p}% ост., 7д: {best_s}% ост.)"}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    def restart_codex(self) -> dict[str, Any]:
        cfg = self._cfg()
        exe = None
        try:
            exe = find_codex_exe(cfg.codex_exe)
        except Exception:
            pass
        ok, msg = restart_codex_desktop(exe)
        return {"ok": ok, "message": msg}

    def import_switcher(self) -> dict[str, Any]:
        ok, msg = import_from_codex_switcher(self._cfg())
        return {"ok": ok, "message": msg}

    def import_current_auth(self) -> dict[str, Any]:
        ok, msg = import_current_codex_auth(self._cfg())
        return {"ok": ok, "message": msg}

    def resume_account(self, account_id: str) -> dict[str, Any]:
        cfg = self._cfg()
        store = StateStore(cfg.state_file)
        st = store.get(account_id)
        st.paused = False
        st.status = "ok"
        st.error_count = 0
        st.last_error = None
        st.next_check_at = None
        store.save()
        return {"ok": True}

    def add_account(self) -> dict[str, Any]:
        cfg = self._cfg()
        try:
            exe = find_codex_exe(cfg.codex_exe)
        except Exception as exc:
            return {"ok": False, "message": str(exc)}
        ok, msg = add_account_via_codex_login(cfg, exe)
        return {"ok": ok, "message": msg}

    def remove_account(self, account_id: str) -> dict[str, Any]:
        cfg = self._cfg()
        ok, msg = remove_local_account(cfg, account_id)
        return {"ok": ok, "message": msg}

    def run_warmup(self, dry_run: bool = False, account_id: str | None = None) -> dict[str, Any]:
        cfg = self._cfg()
        try:
            with FileLock(cfg.lock_file, timeout_sec=5.0):
                store = StateStore(cfg.state_file)
                reports = run_cycle(
                    cfg,
                    store,
                    force=True,
                    dry_run=bool(dry_run),
                    account_filter=account_id,
                    wait_network=False,
                )
            return {
                "ok": True,
                "reports": [{"action": r.action, "label": r.label, "detail": r.detail} for r in reports],
            }
        except LockError as exc:
            return {"ok": False, "error": f"Уже работает другой экземпляр: {exc}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def install_autostart(self, method: str | None = None) -> dict[str, Any]:
        cfg = self._cfg()
        if method in ("task_scheduler", "registry_tray"):
            cfg.autostart_method = method
            save_config(cfg, self._config_path)
        ok, msg = install_autostart(cfg, self._config_path if self._config_path != DEFAULT_CONFIG_PATH else None)
        en, txt = get_autostart_status()
        return {"ok": ok, "message": msg, "status": {"enabled": en, "text": txt}}

    def uninstall_autostart(self) -> dict[str, Any]:
        ok, msg = uninstall_autostart()
        en, txt = get_autostart_status()
        return {"ok": ok, "message": msg, "status": {"enabled": en, "text": txt}}

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            cfg = self._cfg()
            cfg.autostart_method = str(payload.get("autostart_method", cfg.autostart_method))
            cfg.model = str(payload.get("model", cfg.model)).strip() or "gpt-5.6-luna"
            cfg.reasoning_effort = str(payload.get("reasoning_effort", cfg.reasoning_effort)).strip() or "low"
            cfg.ping_text = str(payload.get("ping_text", cfg.ping_text)).strip() or "привет"
            cfg.check_interval_sec = max(60, int(payload.get("check_interval_sec", cfg.check_interval_sec)))
            cfg.post_reset_buffer_sec = max(0, int(payload.get("post_reset_buffer_sec", cfg.post_reset_buffer_sec)))
            cfg.jitter_max_sec = max(0, int(payload.get("jitter_max_sec", cfg.jitter_max_sec)))
            cfg.startup_delay_sec = max(0, int(payload.get("startup_delay_sec", cfg.startup_delay_sec)))
            cfg.skip_if_weekly_used_over = min(100, max(50, int(payload.get("skip_if_weekly_used_over", cfg.skip_if_weekly_used_over))))
            cfg.minimize_to_tray = bool(payload.get("minimize_to_tray", cfg.minimize_to_tray))
            cfg.show_emails_by_default = bool(payload.get("show_emails_by_default", cfg.show_emails_by_default))
            cfg.auto_refresh_min = max(0, int(payload.get("auto_refresh_min", cfg.auto_refresh_min)))
            cfg.restart_codex_on_switch = bool(payload.get("restart_codex_on_switch", cfg.restart_codex_on_switch))
            cfg.auto_switch_on_low_quota = bool(payload.get("auto_switch_on_low_quota", cfg.auto_switch_on_low_quota))
            cfg.auto_switch_threshold_percent = min(50, max(1, int(payload.get("auto_switch_threshold_percent", cfg.auto_switch_threshold_percent))))

            qh = payload.get("quiet_hours") or {}
            cfg.quiet_hours.enabled = bool(qh.get("enabled", cfg.quiet_hours.enabled))
            cfg.quiet_hours.start = str(qh.get("start", cfg.quiet_hours.start))
            cfg.quiet_hours.end = str(qh.get("end", cfg.quiet_hours.end))

            nt = payload.get("notifications") or {}
            cfg.notifications.enabled = bool(nt.get("enabled", cfg.notifications.enabled))
            cfg.notifications.on_warmup = bool(nt.get("on_warmup", cfg.notifications.on_warmup))
            cfg.notifications.on_relay = bool(nt.get("on_relay", cfg.notifications.on_relay))
            cfg.notifications.on_error = bool(nt.get("on_error", cfg.notifications.on_error))

            save_config(cfg, self._config_path)

            en, _ = get_autostart_status()
            if en:
                install_autostart(cfg, self._config_path if self._config_path != DEFAULT_CONFIG_PATH else None)
            en, txt = get_autostart_status()
            return {"ok": True, "config": cfg.to_dict(), "autostart": {"enabled": en, "text": txt}}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # --- Relay API ---
    def list_threads(self) -> dict[str, Any]:
        threads = list_codex_threads(limit=40)
        return {"threads": [t.to_dict() for t in threads]}

    def save_relay_defaults(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            cfg = self._cfg()
            rd = cfg.relay_defaults
            rd.prompt = str(payload.get("prompt", rd.prompt))
            rd.trigger_mode = str(payload.get("trigger_mode", rd.trigger_mode))
            rd.initial_delay_min = int(payload.get("initial_delay_min", rd.initial_delay_min))
            rd.idle_threshold_sec = int(payload.get("idle_threshold_sec", rd.idle_threshold_sec))
            rd.interval_min = int(payload.get("interval_min", rd.interval_min))
            rd.max_cycles = int(payload.get("max_cycles", rd.max_cycles))
            rd.max_primary_percent = int(payload.get("max_primary_percent", rd.max_primary_percent))
            rd.model_override = str(payload.get("model_override", rd.model_override))
            rd.effort_override = str(payload.get("effort_override", rd.effort_override))
            rd.auto_review = bool(payload.get("auto_review", rd.auto_review))
            rd.stop_at_hhmm = str(payload.get("stop_at_hhmm", rd.stop_at_hhmm))
            rd.keep_awake = bool(payload.get("keep_awake", rd.keep_awake))
            rd.auto_close_codex = bool(payload.get("auto_close_codex", rd.auto_close_codex))
            if isinstance(payload.get("account_order"), list):
                rd.account_order = [str(x) for x in payload["account_order"]]
            save_config(cfg, self._config_path)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def start_relay(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._relay_runner and self._relay_runner.is_running:
            return {"ok": False, "error": "Эстафета уже запущена."}
        self.save_relay_defaults(payload)
        cfg = self._cfg()
        try:
            rcfg = RelayConfig(
                thread_id=str(payload["thread_id"]),
                prompt=str(payload.get("prompt") or "продолжай"),
                trigger_mode=str(payload.get("trigger_mode") or "smart"),
                account_ids=[str(x) for x in (payload.get("account_ids") or [])],
                initial_delay_min=max(0, int(payload.get("initial_delay_min", 0))),
                idle_threshold_sec=max(10, int(payload.get("idle_threshold_sec", 90))),
                interval_min=max(5, int(payload.get("interval_min", 45))),
                max_cycles=max(1, int(payload.get("max_cycles", 8))),
                max_primary_percent=min(99, max(20, int(payload.get("max_primary_percent", 95)))),
                model_override=str(payload.get("model_override") or ""),
                effort_override=str(payload.get("effort_override") or ""),
                auto_review=bool(payload.get("auto_review", True)),
                stop_at_hhmm=str(payload.get("stop_at_hhmm") or ""),
                keep_awake=bool(payload.get("keep_awake", True)),
                auto_close_codex=bool(payload.get("auto_close_codex", True)),
            )
        except Exception as exc:
            return {"ok": False, "error": f"Некорректные параметры: {exc}"}

        def _on_log(line: str):
            self._eval_js(f"window._onRelayLog && window._onRelayLog({json.dumps(line)})")

        def _on_state(st: dict):
            self._eval_js(f"window._onRelayState && window._onRelayState({json.dumps(st)})")

        self._relay_runner = RelayRunner(cfg, rcfg, on_log=_on_log, on_state=_on_state)
        self._relay_runner.start()
        return {"ok": True}

    def stop_relay(self) -> dict[str, Any]:
        if self._relay_runner:
            self._relay_runner.stop()
        return {"ok": True}

    # --- Built-in Chat Client API ---
    def chat_list_threads(self, limit: int = 80) -> dict[str, Any]:
        return {"threads": list_chat_threads(limit=limit)}

    def chat_get_history(
        self,
        thread_id: str,
        limit: int = 120,
        before_ordinal: int | None = None,
        after_ordinal: int | None = None,
    ) -> dict[str, Any]:
        return get_thread_history(
            thread_id,
            limit=limit,
            before_ordinal=before_ordinal,
            after_ordinal=after_ordinal,
        )

    def chat_send(self, payload: dict[str, Any]) -> dict[str, Any]:
        prompt = str(payload.get("prompt") or "").strip()
        if not prompt:
            return {"ok": False, "error": "Введите сообщение."}
        req = ChatSendRequest(
            prompt=prompt,
            thread_id=payload.get("thread_id") or None,
            cwd=payload.get("cwd") or None,
            model=str(payload.get("model") or ""),
            effort=str(payload.get("effort") or ""),
            access_mode=str(payload.get("access_mode") or "full"),
            account_id=str(payload.get("account_id") or "auto"),
            images=[str(x) for x in (payload.get("images") or []) if x],
            auto_switch_on_limit=bool(payload.get("auto_switch_on_limit", True)),
            auto_close_codex=bool(payload.get("auto_close_codex", True)),
        )
        ok, msg = self._chat_runner.start(req)
        return {"ok": ok, "message": msg}

    def chat_stop(self) -> dict[str, Any]:
        self._chat_runner.stop()
        return {"ok": True}

    def chat_status(self) -> dict[str, Any]:
        return self._chat_runner.status_dict()

    def chat_save_pasted_image(self, data_url: str, filename: str = "paste.png") -> dict[str, Any]:
        try:
            saved = save_uploaded_image(data_url, filename)
            thumb = make_image_data_url(saved, max_dim=160)
            return {"ok": True, "path": saved, "name": pathlib.Path(saved).name, "thumb": thumb}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def chat_get_image(self, path: str, max_dim: int = 1600) -> dict[str, Any]:
        url = make_image_data_url(path, max_dim=max_dim)
        return {"ok": bool(url), "data_url": url}

    def chat_pick_folder(self) -> dict[str, Any]:
        w = self._window
        if w is None:
            return {"ok": False, "path": ""}
        try:
            import webview

            dlg = getattr(webview, "FileDialog", None)
            mode = dlg.FOLDER if dlg is not None else webview.FOLDER_DIALOG
            res = w.create_file_dialog(mode)
            if res and len(res) > 0:
                return {"ok": True, "path": str(res[0])}
            return {"ok": False, "path": ""}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def chat_pick_images(self) -> dict[str, Any]:
        w = self._window
        if w is None:
            return {"ok": False, "files": []}
        try:
            import webview

            dlg = getattr(webview, "FileDialog", None)
            mode = dlg.OPEN if dlg is not None else webview.OPEN_DIALOG
            res = w.create_file_dialog(
                mode,
                allow_multiple=True,
                file_types=("Изображения (*.png;*.jpg;*.jpeg;*.webp;*.gif)", "Все файлы (*.*)"),
            )
            items = []
            for p in (res or []):
                p_str = str(p)
                items.append({"path": p_str, "name": pathlib.Path(p_str).name, "thumb": make_image_data_url(p_str, max_dim=160)})
            return {"ok": True, "files": items}
        except Exception as exc:
            return {"ok": False, "files": [], "error": str(exc)}

    def chat_archive_thread(self, thread_id: str) -> dict[str, Any]:
        try:
            exe = find_codex_exe(self._cfg().codex_exe)
            ok, msg = archive_chat_thread(exe, thread_id)
            return {"ok": ok, "message": msg}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    def chat_delete_thread(self, thread_id: str) -> dict[str, Any]:
        try:
            exe = find_codex_exe(self._cfg().codex_exe)
            ok, msg = delete_chat_thread(exe, thread_id)
            return {"ok": ok, "message": msg}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    def open_path(self, path: str) -> dict[str, Any]:
        p = pathlib.Path(path)
        if p.exists():
            if os.name == "nt":
                os.startfile(str(p))
            else:
                subprocess.Popen(["xdg-open", str(p)])
        return {"ok": True}

    # --- Logs & Folders ---
    def get_logs(self) -> dict[str, Any]:
        cfg = self._cfg()
        p = pathlib.Path(cfg.log_file)
        if not p.exists():
            return {"lines": []}
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
            return {"lines": lines}
        except Exception as exc:
            return {"lines": [f"Ошибка чтения лога: {exc}"]}

    def clear_logs(self) -> dict[str, Any]:
        cfg = self._cfg()
        p = pathlib.Path(cfg.log_file)
        try:
            p.write_text("", encoding="utf-8")
        except Exception:
            pass
        return {"ok": True}

    def open_folder(self, which: str) -> dict[str, Any]:
        if which == "codex":
            target = pathlib.Path.home() / ".codex"
        elif which == "switcher":
            target = pathlib.Path.home() / ".codex-switcher"
        else:
            target = get_app_dir()
        if target.exists():
            if os.name == "nt":
                os.startfile(str(target))
            else:
                subprocess.Popen(["xdg-open", str(target)])
        return {"ok": True}

    # --- Background scheduler loop when app stays running in system tray ---
    def start_tray_background_loop(self) -> None:
        def _loop():
            # Wait a few seconds after launch before first silent tick
            for _ in range(15):
                if self._bg_stop.is_set():
                    return
                time.sleep(1)
            while not self._bg_stop.is_set():
                cfg = self._cfg()
                try:
                    with FileLock(cfg.lock_file, timeout_sec=0.0):
                        store = StateStore(cfg.state_file)
                        run_cycle(cfg, store, force=False, dry_run=False, wait_network=False)
                except LockError:
                    pass
                except Exception as exc:
                    logger.debug("Tray background tick error: %s", exc)
                sleep_s = max(60, int(cfg.check_interval_sec))
                for _ in range(sleep_s):
                    if self._bg_stop.is_set():
                        return
                    time.sleep(1)

        threading.Thread(target=_loop, daemon=True).start()


def _create_tray_icon(api: WebApi):
    """Start pystray system tray icon in a daemon thread."""
    try:
        import pystray
        from PIL import Image
    except Exception as exc:
        logger.debug("System tray unavailable: %s", exc)
        return None

    icon_path = _resource_path("assets/icon.ico")
    try:
        img = Image.open(icon_path)
    except Exception:
        img = Image.new("RGBA", (64, 64), (59, 130, 246, 255))

    def _show_window(icon=None, item=None):
        if api._window:
            try:
                api._window.show()
                api._window.restore()
            except Exception:
                pass

    def _warmup_now(icon=None, item=None):
        threading.Thread(target=lambda: api.run_warmup(dry_run=False, account_id=None), daemon=True).start()

    def _switch_best(icon=None, item=None):
        threading.Thread(target=lambda: api.switch_to_best_account(), daemon=True).start()

    def _restart_codex(icon=None, item=None):
        threading.Thread(target=lambda: api.restart_codex(), daemon=True).start()

    def _quit_app(icon=None, item=None):
        api._force_quit = True
        api._bg_stop.set()
        _set_keep_awake(False)
        if api._relay_runner and api._relay_runner.is_running:
            api._relay_runner.stop()
        if api._chat_runner and api._chat_runner.is_running:
            api._chat_runner.stop()
        if api._tray_icon:
            try:
                api._tray_icon.stop()
            except Exception:
                pass
        if api._window:
            try:
                api._window.destroy()
            except Exception:
                pass

    menu = pystray.Menu(
        pystray.MenuItem("Открыть Codex Warmup", _show_window, default=True),
        pystray.MenuItem("Переключить на лучший аккаунт", _switch_best),
        pystray.MenuItem("Прогреть свободные сейчас", _warmup_now),
        pystray.MenuItem("Перезапустить Codex Desktop", _restart_codex),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход", _quit_app),
    )
    tray = pystray.Icon("CodexWarmup", img, "Codex Warmup", menu)
    api._tray_icon = tray
    threading.Thread(target=tray.run, daemon=True).start()
    return tray


def launch_gui(config_path: pathlib.Path | None = None, minimized: bool = False) -> int:
    try:
        import webview

        api = WebApi(config_path=config_path)
        html_file = _resource_path("codex_warmup/web/index.html")
        if not html_file.exists():
            html_file = pathlib.Path(__file__).resolve().parent / "web" / "index.html"

        window = webview.create_window(
            title="Codex Warmup",
            url=html_file.as_uri(),
            js_api=api,
            width=1220,
            height=780,
            min_size=(920, 600),
            background_color="#161616",
            hidden=minimized,
        )
        api._window = window

        def _on_closing():
            if api._force_quit:
                return True
            cfg = api._cfg()
            if cfg.minimize_to_tray and api._tray_icon is not None:
                window.hide()
                return False
            api._bg_stop.set()
            if api._relay_runner and api._relay_runner.is_running:
                api._relay_runner.stop()
            if api._tray_icon:
                try:
                    api._tray_icon.stop()
                except Exception:
                    pass
            return True

        window.events.closing += _on_closing

        def _on_loaded():
            if api._cfg().keep_pc_awake:
                _set_keep_awake(True)
            _create_tray_icon(api)
            api.start_tray_background_loop()

        webview.start(_on_loaded, gui="edgechromium", debug=False)
        return 0
    except Exception:
        logger.exception("Fatal error launching WebView2 GUI")
        raise
