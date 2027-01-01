"""Configuration loading and defaults for codex-warmup."""

from __future__ import annotations

import json
import pathlib
import sys
from dataclasses import dataclass, field
from typing import Any


def get_app_dir() -> pathlib.Path:
    """Return portable base directory: next to the .exe when frozen, else project root."""
    if getattr(sys, "frozen", False):
        return pathlib.Path(sys.executable).resolve().parent
    return pathlib.Path(__file__).resolve().parent.parent


PROJECT_ROOT = get_app_dir()
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"
DEFAULT_STATE_PATH = PROJECT_ROOT / "state.json"
DEFAULT_LOCAL_ACCOUNTS_PATH = PROJECT_ROOT / "accounts_local.json"
DEFAULT_LOG_PATH = PROJECT_ROOT / "logs" / "warmup.log"
DEFAULT_LOCK_PATH = PROJECT_ROOT / "warmup.lock"


@dataclass
class QuietHoursConfig:
    enabled: bool = False
    start: str = "23:00"
    end: str = "07:00"


@dataclass
class NotificationsConfig:
    enabled: bool = True
    on_warmup: bool = True
    on_error: bool = True
    on_relay: bool = True


@dataclass
class AccountOverride:
    enabled: bool = True
    label: str | None = None


@dataclass
class RelayDefaultsConfig:
    prompt: str = "продолжай"
    trigger_mode: str = "smart"  # "smart" | "interval"
    initial_delay_min: int = 0
    interval_min: int = 45
    idle_threshold_sec: int = 90
    max_primary_percent: int = 95
    max_cycles: int = 8
    model_override: str = ""
    effort_override: str = ""
    auto_review: bool = True
    stop_at_hhmm: str = "08:00"
    keep_awake: bool = True
    auto_close_codex: bool = True
    account_order: list[str] = field(default_factory=list)


@dataclass
class AppConfig:
    accounts_file: str = str(pathlib.Path.home() / ".codex-switcher" / "accounts.json")
    local_accounts_file: str = str(DEFAULT_LOCAL_ACCOUNTS_PATH)
    switcher_lock_file: str = str(pathlib.Path.home() / ".codex-switcher" / "provider-accounts.lock")
    codex_auth_file: str = str(pathlib.Path.home() / ".codex" / "auth.json")
    codex_exe: str = "auto"
    model: str = "gpt-5.6-luna"
    reasoning_effort: str = "low"
    ping_text: str = "привет"
    startup_delay_sec: int = 30
    network_check_timeout_sec: int = 180
    post_reset_buffer_sec: int = 30
    jitter_max_sec: int = 60
    check_interval_sec: int = 120
    rate_limit_recheck_sec: int = 900
    probe_timeout_sec: int = 30
    ping_timeout_sec: int = 90
    mode: str = "scheduler"  # "scheduler" | "daemon"
    autostart_method: str = "task_scheduler"  # "task_scheduler" | "registry_tray"
    minimize_to_tray: bool = True
    keep_pc_awake: bool = False
    limit_display_mode: str = "remaining"  # "remaining" (like Codex) | "used"
    show_emails_by_default: bool = False
    auto_refresh_min: int = 5
    skip_if_weekly_used_over: int = 98
    low_quota_alert_percent: int = 15
    restart_codex_on_switch: bool = False
    auto_switch_on_low_quota: bool = False
    auto_switch_threshold_percent: int = 10
    auto_discover_accounts: bool = True
    accounts: dict[str, AccountOverride] = field(default_factory=dict)
    quiet_hours: QuietHoursConfig = field(default_factory=QuietHoursConfig)
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    relay_defaults: RelayDefaultsConfig = field(default_factory=RelayDefaultsConfig)
    log_max_bytes: int = 1_048_576
    log_backup_count: int = 5
    state_file: str = str(DEFAULT_STATE_PATH)
    log_file: str = str(DEFAULT_LOG_PATH)
    lock_file: str = str(DEFAULT_LOCK_PATH)

    def to_dict(self) -> dict[str, Any]:
        return {
            "accounts_file": self.accounts_file,
            "local_accounts_file": self.local_accounts_file,
            "switcher_lock_file": self.switcher_lock_file,
            "codex_auth_file": self.codex_auth_file,
            "codex_exe": self.codex_exe,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "ping_text": self.ping_text,
            "startup_delay_sec": self.startup_delay_sec,
            "network_check_timeout_sec": self.network_check_timeout_sec,
            "post_reset_buffer_sec": self.post_reset_buffer_sec,
            "jitter_max_sec": self.jitter_max_sec,
            "check_interval_sec": self.check_interval_sec,
            "rate_limit_recheck_sec": self.rate_limit_recheck_sec,
            "probe_timeout_sec": self.probe_timeout_sec,
            "ping_timeout_sec": self.ping_timeout_sec,
            "mode": self.mode,
            "autostart_method": self.autostart_method,
            "minimize_to_tray": self.minimize_to_tray,
            "keep_pc_awake": self.keep_pc_awake,
            "limit_display_mode": self.limit_display_mode,
            "show_emails_by_default": self.show_emails_by_default,
            "auto_refresh_min": self.auto_refresh_min,
            "skip_if_weekly_used_over": self.skip_if_weekly_used_over,
            "low_quota_alert_percent": self.low_quota_alert_percent,
            "restart_codex_on_switch": self.restart_codex_on_switch,
            "auto_switch_on_low_quota": self.auto_switch_on_low_quota,
            "auto_switch_threshold_percent": self.auto_switch_threshold_percent,
            "auto_discover_accounts": self.auto_discover_accounts,
            "accounts": {
                k: {"enabled": v.enabled, **({"label": v.label} if v.label else {})}
                for k, v in self.accounts.items()
            },
            "quiet_hours": {
                "enabled": self.quiet_hours.enabled,
                "start": self.quiet_hours.start,
                "end": self.quiet_hours.end,
            },
            "notifications": {
                "enabled": self.notifications.enabled,
                "on_warmup": self.notifications.on_warmup,
                "on_error": self.notifications.on_error,
                "on_relay": self.notifications.on_relay,
            },
            "relay_defaults": {
                "prompt": self.relay_defaults.prompt,
                "trigger_mode": self.relay_defaults.trigger_mode,
                "initial_delay_min": self.relay_defaults.initial_delay_min,
                "interval_min": self.relay_defaults.interval_min,
                "idle_threshold_sec": self.relay_defaults.idle_threshold_sec,
                "max_primary_percent": self.relay_defaults.max_primary_percent,
                "max_cycles": self.relay_defaults.max_cycles,
                "model_override": self.relay_defaults.model_override,
                "effort_override": self.relay_defaults.effort_override,
                "auto_review": self.relay_defaults.auto_review,
                "stop_at_hhmm": self.relay_defaults.stop_at_hhmm,
                "keep_awake": self.relay_defaults.keep_awake,
                "auto_close_codex": self.relay_defaults.auto_close_codex,
                "account_order": self.relay_defaults.account_order,
            },
            "log_max_bytes": self.log_max_bytes,
            "log_backup_count": self.log_backup_count,
            "state_file": self.state_file,
            "log_file": self.log_file,
            "lock_file": self.lock_file,
        }


def load_available_models() -> list[dict[str, Any]]:
    """Read available visible models and supported reasoning efforts from ~/.codex/models_cache.json."""
    mc_path = pathlib.Path.home() / ".codex" / "models_cache.json"
    fallback = [
        {"slug": "gpt-5.6-luna", "display": "GPT-5.6-Luna", "efforts": ["low", "medium", "high", "xhigh", "max"]},
        {"slug": "gpt-6-luna", "display": "GPT-6-Luna", "efforts": ["low", "medium", "high", "xhigh", "max"]},
    ]
    if not mc_path.exists():
        return fallback
    try:
        raw = json.loads(mc_path.read_text(encoding="utf-8"))
        models = raw.get("models", []) if isinstance(raw, dict) else raw
        out: list[dict[str, Any]] = []
        for m in models:
            if not isinstance(m, dict):
                continue
            if m.get("visibility") == "hide":
                continue
            slug = m.get("slug") or m.get("id")
            if not slug:
                continue
            effs = m.get("supported_reasoning_levels") or []
            if effs and isinstance(effs[0], dict):
                effs = [e.get("effort") for e in effs if e.get("effort")]
            out.append(
                {
                    "slug": str(slug),
                    "display": str(m.get("display_name") or slug),
                    "efforts": effs or ["low", "medium", "high"],
                }
            )
        return out or fallback
    except Exception:
        return fallback


def load_config(config_path: pathlib.Path | None = None) -> AppConfig:
    """Load config.json, creating a default file if it does not exist."""
    path = config_path or DEFAULT_CONFIG_PATH
    if not path.exists():
        cfg = AppConfig()
        save_config(cfg, path)
        return cfg

    raw = json.loads(path.read_text(encoding="utf-8"))
    cfg = AppConfig()

    scalar_fields = [
        "accounts_file",
        "local_accounts_file",
        "switcher_lock_file",
        "codex_auth_file",
        "codex_exe",
        "model",
        "reasoning_effort",
        "ping_text",
        "startup_delay_sec",
        "network_check_timeout_sec",
        "post_reset_buffer_sec",
        "jitter_max_sec",
        "check_interval_sec",
        "rate_limit_recheck_sec",
        "probe_timeout_sec",
        "ping_timeout_sec",
        "mode",
        "autostart_method",
        "minimize_to_tray",
        "keep_pc_awake",
        "limit_display_mode",
        "show_emails_by_default",
        "auto_refresh_min",
        "skip_if_weekly_used_over",
        "low_quota_alert_percent",
        "restart_codex_on_switch",
        "auto_switch_on_low_quota",
        "auto_switch_threshold_percent",
        "auto_discover_accounts",
        "log_max_bytes",
        "log_backup_count",
        "state_file",
        "log_file",
        "lock_file",
    ]
    for name in scalar_fields:
        if name in raw:
            setattr(cfg, name, raw[name])

    qh = raw.get("quiet_hours")
    if isinstance(qh, dict):
        cfg.quiet_hours = QuietHoursConfig(
            enabled=bool(qh.get("enabled", False)),
            start=str(qh.get("start", "23:00")),
            end=str(qh.get("end", "07:00")),
        )

    nt = raw.get("notifications")
    if isinstance(nt, dict):
        cfg.notifications = NotificationsConfig(
            enabled=bool(nt.get("enabled", True)),
            on_warmup=bool(nt.get("on_warmup", True)),
            on_error=bool(nt.get("on_error", True)),
            on_relay=bool(nt.get("on_relay", True)),
        )

    rd = raw.get("relay_defaults")
    if isinstance(rd, dict):
        cfg.relay_defaults = RelayDefaultsConfig(
            prompt=str(rd.get("prompt", "продолжай")),
            trigger_mode=str(rd.get("trigger_mode", "smart")),
            initial_delay_min=int(rd.get("initial_delay_min", 0)),
            interval_min=int(rd.get("interval_min", 45)),
            idle_threshold_sec=int(rd.get("idle_threshold_sec", 90)),
            max_primary_percent=int(rd.get("max_primary_percent", 95)),
            max_cycles=int(rd.get("max_cycles", 8)),
            model_override=str(rd.get("model_override", "")),
            effort_override=str(rd.get("effort_override", "")),
            auto_review=bool(rd.get("auto_review", True)),
            stop_at_hhmm=str(rd.get("stop_at_hhmm", "08:00")),
            keep_awake=bool(rd.get("keep_awake", True)),
            auto_close_codex=bool(rd.get("auto_close_codex", True)),
            account_order=list(rd.get("account_order", [])),
        )

    accs = raw.get("accounts")
    if isinstance(accs, dict):
        parsed: dict[str, AccountOverride] = {}
        for k, v in accs.items():
            if isinstance(v, dict):
                parsed[k] = AccountOverride(
                    enabled=bool(v.get("enabled", True)),
                    label=v.get("label"),
                )
            elif isinstance(v, bool):
                parsed[k] = AccountOverride(enabled=v)
        cfg.accounts = parsed

    return cfg


def save_config(cfg: AppConfig, config_path: pathlib.Path | None = None) -> None:
    """Atomically write config.json."""
    path = config_path or DEFAULT_CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
