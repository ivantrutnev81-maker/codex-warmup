"""Unified account storage: works standalone (built-in codex login + ~/.codex/auth.json)
AND seamlessly reads/syncs ~/.codex-switcher/accounts.json when Codex Switcher is installed.
"""

from __future__ import annotations

import base64
import datetime
import json
import logging
import os
import pathlib
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from typing import Any

from .config import AppConfig
from .lock import FileLock
from .security import mask_email

logger = logging.getLogger("codex_warmup.switcher")
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


@dataclass
class SwitcherAccount:
    id: str
    email: str
    masked_email: str
    label: str
    plan_type: str
    auth_mode: str
    account_id: str
    id_token: str
    access_token: str
    refresh_token: str
    last_used_at: str | None
    is_active_in_switcher: bool
    enabled: bool = True
    source: str = "switcher"  # "switcher" | "local" | "codex_auth"

    def to_auth_json(self) -> dict[str, Any]:
        last_refresh = self.last_used_at or (
            datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        )
        return {
            "tokens": {
                "id_token": self.id_token,
                "access_token": self.access_token,
                "refresh_token": self.refresh_token,
                "account_id": self.account_id,
            },
            "last_refresh": last_refresh,
        }


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    try:
        parts = (token or "").split(".")
        if len(parts) < 2:
            return {}
        pad = "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(parts[1] + pad))
    except Exception:
        return {}


def _extract_profile_from_tokens(tokens: dict[str, Any]) -> tuple[str, str, str]:
    """Return (email, plan_type, chatgpt_account_id) from OAuth tokens."""
    claims = _decode_jwt_payload(str(tokens.get("id_token") or ""))
    auth_claims = claims.get("https://api.openai.com/auth") or {}
    email = str(claims.get("email") or "")
    plan = str(auth_claims.get("chatgpt_plan_type") or "plus")
    acc_id = str(tokens.get("account_id") or auth_claims.get("chatgpt_account_id") or "")
    return email, plan, acc_id


def _match_override(cfg: AppConfig, acc_id: str, email: str, masked: str):
    for key, ov in cfg.accounts.items():
        k = key.strip().lower()
        if (
            k == acc_id.lower()
            or acc_id.lower().startswith(k)
            or (email and k == email.lower())
            or k == masked.lower()
        ):
            return ov
    return None


def _get_active_codex_account_id(cfg: AppConfig) -> str:
    codex_auth = pathlib.Path(cfg.codex_auth_file)
    if not codex_auth.exists():
        return ""
    try:
        raw = json.loads(codex_auth.read_text(encoding="utf-8"))
        return str((raw.get("tokens") or {}).get("account_id") or "")
    except Exception:
        return ""


def _build_account(
    cfg: AppConfig,
    *,
    acc_id: str,
    email: str,
    plan_type: str,
    auth_mode: str,
    chatgpt_acc_id: str,
    id_token: str,
    access_token: str,
    refresh_token: str,
    last_used_at: str | None,
    is_active: bool,
    source: str,
) -> SwitcherAccount:
    masked = mask_email(email)
    override = _match_override(cfg, acc_id, email, masked)
    if override is not None:
        enabled = override.enabled
        label = override.label or masked
    else:
        enabled = cfg.auto_discover_accounts
        label = masked

    return SwitcherAccount(
        id=acc_id,
        email=email,
        masked_email=masked,
        label=label,
        plan_type=plan_type or "plus",
        auth_mode=auth_mode or "chat_g_p_t",
        account_id=chatgpt_acc_id,
        id_token=id_token,
        access_token=access_token,
        refresh_token=refresh_token,
        last_used_at=last_used_at,
        is_active_in_switcher=is_active,
        enabled=enabled,
        source=source,
    )


def load_accounts(cfg: AppConfig) -> list[SwitcherAccount]:
    """Load accounts from codex-switcher (if installed), local standalone store, and active ~/.codex/auth.json."""
    active_codex_acc_id = _get_active_codex_account_id(cfg)
    accounts: list[SwitcherAccount] = []
    seen_chatgpt_ids: set[str] = set()
    seen_ids: set[str] = set()

    # 1. Optional codex-switcher accounts.json
    switcher_path = pathlib.Path(cfg.accounts_file)
    if switcher_path.exists():
        try:
            raw = json.loads(switcher_path.read_text(encoding="utf-8"))
            switcher_active_id = raw.get("active_account_id")
            for item in raw.get("accounts", []):
                ad = item.get("auth_data") or {}
                if not ad.get("access_token") or not ad.get("refresh_token"):
                    continue
                acc_id = str(item.get("id") or "")
                email = str(item.get("email") or item.get("name") or "")
                cg_id = str(ad.get("account_id") or "")
                is_active = (
                    (cg_id == active_codex_acc_id and bool(active_codex_acc_id))
                    or (not active_codex_acc_id and acc_id == switcher_active_id)
                )
                acc = _build_account(
                    cfg,
                    acc_id=acc_id,
                    email=email,
                    plan_type=str(item.get("plan_type") or "plus"),
                    auth_mode=str(item.get("auth_mode") or "chat_g_p_t"),
                    chatgpt_acc_id=cg_id,
                    id_token=str(ad.get("id_token") or ""),
                    access_token=str(ad.get("access_token") or ""),
                    refresh_token=str(ad.get("refresh_token") or ""),
                    last_used_at=item.get("last_used_at"),
                    is_active=is_active,
                    source="switcher",
                )
                accounts.append(acc)
                seen_ids.add(acc_id)
                if cg_id:
                    seen_chatgpt_ids.add(cg_id)
        except Exception as exc:
            logger.warning("Could not read codex-switcher accounts.json: %s", exc)

    # 2. Standalone local accounts store (accounts_local.json next to CodexWarmup.exe)
    local_path = pathlib.Path(cfg.local_accounts_file)
    if local_path.exists():
        try:
            raw = json.loads(local_path.read_text(encoding="utf-8"))
            for item in raw.get("accounts", []):
                ad = item.get("auth_data") or {}
                if not ad.get("access_token") or not ad.get("refresh_token"):
                    continue
                acc_id = str(item.get("id") or "")
                cg_id = str(ad.get("account_id") or "")
                if acc_id in seen_ids or (cg_id and cg_id in seen_chatgpt_ids):
                    continue
                email = str(item.get("email") or "")
                is_active = bool(cg_id and cg_id == active_codex_acc_id)
                acc = _build_account(
                    cfg,
                    acc_id=acc_id,
                    email=email,
                    plan_type=str(item.get("plan_type") or "plus"),
                    auth_mode=str(item.get("auth_mode") or "chat_g_p_t"),
                    chatgpt_acc_id=cg_id,
                    id_token=str(ad.get("id_token") or ""),
                    access_token=str(ad.get("access_token") or ""),
                    refresh_token=str(ad.get("refresh_token") or ""),
                    last_used_at=item.get("last_used_at"),
                    is_active=is_active,
                    source="local",
                )
                accounts.append(acc)
                seen_ids.add(acc_id)
                if cg_id:
                    seen_chatgpt_ids.add(cg_id)
        except Exception as exc:
            logger.warning("Could not read local accounts store: %s", exc)

    # 3. Auto-detect active ~/.codex/auth.json when not yet present in switcher or local store
    codex_auth = pathlib.Path(cfg.codex_auth_file)
    if codex_auth.exists():
        try:
            raw = json.loads(codex_auth.read_text(encoding="utf-8"))
            tokens = raw.get("tokens") or {}
            if tokens.get("access_token") and tokens.get("refresh_token"):
                email, plan, cg_id = _extract_profile_from_tokens(tokens)
                if not cg_id or cg_id not in seen_chatgpt_ids:
                    acc_id = cg_id or "codex-active-auth"
                    acc = _build_account(
                        cfg,
                        acc_id=acc_id,
                        email=email or "codex-account",
                        plan_type=plan,
                        auth_mode="chat_g_p_t",
                        chatgpt_acc_id=cg_id,
                        id_token=str(tokens.get("id_token") or ""),
                        access_token=str(tokens.get("access_token") or ""),
                        refresh_token=str(tokens.get("refresh_token") or ""),
                        last_used_at=raw.get("last_refresh"),
                        is_active=True,
                        source="codex_auth",
                    )
                    accounts.append(acc)
        except Exception as exc:
            logger.warning("Could not read ~/.codex/auth.json: %s", exc)

    return accounts


def _save_to_local_store(cfg: AppConfig, tokens: dict[str, Any], last_refresh: str | None = None) -> SwitcherAccount:
    """Insert or update an account inside standalone accounts_local.json."""
    email, plan, cg_id = _extract_profile_from_tokens(tokens)
    local_path = pathlib.Path(cfg.local_accounts_file)
    local_path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")

    raw: dict[str, Any] = {"version": 1, "accounts": []}
    if local_path.exists():
        try:
            raw = json.loads(local_path.read_text(encoding="utf-8"))
        except Exception:
            raw = {"version": 1, "accounts": []}

    accs = raw.setdefault("accounts", [])
    matched = None
    for item in accs:
        ad = item.get("auth_data") or {}
        if (cg_id and ad.get("account_id") == cg_id) or (email and item.get("email") == email):
            matched = item
            break

    auth_data = {
        "type": "chat_g_p_t",
        "id_token": str(tokens.get("id_token") or ""),
        "access_token": str(tokens.get("access_token") or ""),
        "refresh_token": str(tokens.get("refresh_token") or ""),
        "account_id": cg_id,
    }

    if matched is not None:
        matched["email"] = email or matched.get("email", "")
        matched["plan_type"] = plan
        matched["auth_data"] = auth_data
        matched["last_used_at"] = last_refresh or now_iso
        acc_id = str(matched["id"])
    else:
        acc_id = str(uuid.uuid4())
        accs.append(
            {
                "id": acc_id,
                "name": email or acc_id[:8],
                "email": email,
                "plan_type": plan,
                "auth_mode": "chat_g_p_t",
                "auth_data": auth_data,
                "created_at": now_iso,
                "last_used_at": last_refresh or now_iso,
            }
        )

    tmp = local_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, local_path)

    return _build_account(
        cfg,
        acc_id=acc_id,
        email=email,
        plan_type=plan,
        auth_mode="chat_g_p_t",
        chatgpt_acc_id=cg_id,
        id_token=auth_data["id_token"],
        access_token=auth_data["access_token"],
        refresh_token=auth_data["refresh_token"],
        last_used_at=last_refresh or now_iso,
        is_active=False,
        source="local",
    )


def add_account_via_codex_login(cfg: AppConfig, codex_exe: str, timeout_sec: int = 240) -> tuple[bool, str]:
    """Run official `codex login` in an isolated temporary CODEX_HOME and save the account locally."""
    with tempfile.TemporaryDirectory(prefix="codex_warmup_login_") as tmp_dir:
        tmp_path = pathlib.Path(tmp_dir)
        env = os.environ.copy()
        env["CODEX_HOME"] = str(tmp_path)

        try:
            proc = subprocess.run(
                [codex_exe, "login"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                env=env,
                creationflags=CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            return False, "Время ожидания входа истекло (4 мин)."
        except Exception as exc:
            return False, f"Не удалось запустить codex login: {exc}"

        auth_file = tmp_path / "auth.json"
        if proc.returncode != 0 or not auth_file.exists():
            err = (proc.stderr or proc.stdout or f"код {proc.returncode}").strip()[-260:]
            return False, f"Вход не завершён: {err}"

        try:
            auth_raw = json.loads(auth_file.read_text(encoding="utf-8"))
            tokens = auth_raw.get("tokens") or {}
            if not tokens.get("access_token") or not tokens.get("refresh_token"):
                return False, "Полученный auth.json не содержит OAuth-токенов."
            acc = _save_to_local_store(cfg, tokens, auth_raw.get("last_refresh"))
            logger.info("Added standalone account %s (%s)", acc.masked_email, acc.id[:8])
            return True, f"Аккаунт {acc.masked_email} добавлен!"
        except Exception as exc:
            return False, f"Ошибка сохранения аккаунта: {exc}"


def remove_local_account(cfg: AppConfig, account_id: str) -> tuple[bool, str]:
    """Remove an account from standalone accounts_local.json."""
    local_path = pathlib.Path(cfg.local_accounts_file)
    if not local_path.exists():
        return False, "Локальный файл аккаунтов не найден."
    try:
        raw = json.loads(local_path.read_text(encoding="utf-8"))
        before = len(raw.get("accounts", []))
        raw["accounts"] = [a for a in raw.get("accounts", []) if a.get("id") != account_id]
        if len(raw["accounts"]) == before:
            return False, "Этот аккаунт управляется Codex Switcher (удалите его там)."
        tmp = local_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, local_path)
        return True, "Аккаунт удалён из локального списка."
    except Exception as exc:
        return False, str(exc)


def sync_refreshed_tokens(
    cfg: AppConfig,
    account: SwitcherAccount,
    updated_auth_json: dict[str, Any],
) -> bool:
    """Sync refreshed OAuth tokens back to the account's store (switcher / local) and active auth.json."""
    tokens = updated_auth_json.get("tokens") or {}
    new_access = tokens.get("access_token")
    new_refresh = tokens.get("refresh_token")
    new_id = tokens.get("id_token")
    new_account_id = tokens.get("account_id") or account.account_id

    if not new_access or not new_refresh:
        return False

    changed = (
        new_access != account.access_token
        or new_refresh != account.refresh_token
        or (new_id and new_id != account.id_token)
    )
    if not changed:
        return False

    logger.info(
        "Detected refreshed OAuth tokens for %s (%s); syncing back to %s store",
        account.label,
        account.id[:8],
        account.source,
    )
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")

    # Sync to codex-switcher if that's the source
    if account.source == "switcher":
        accounts_path = pathlib.Path(cfg.accounts_file)
        lock_path = pathlib.Path(cfg.switcher_lock_file)
        if accounts_path.exists():
            with FileLock(lock_path, timeout_sec=15.0):
                raw = json.loads(accounts_path.read_text(encoding="utf-8"))
                updated = False
                for item in raw.get("accounts", []):
                    if item.get("id") == account.id:
                        ad = item.setdefault("auth_data", {})
                        ad["access_token"] = new_access
                        ad["refresh_token"] = new_refresh
                        if new_id:
                            ad["id_token"] = new_id
                        if new_account_id:
                            ad["account_id"] = new_account_id
                        updated = True
                        break
                if updated:
                    tmp = accounts_path.with_suffix(".json.warmup.tmp")
                    tmp.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    os.replace(tmp, accounts_path)

    # Sync to standalone accounts_local.json if that's the source
    elif account.source == "local":
        local_path = pathlib.Path(cfg.local_accounts_file)
        if local_path.exists():
            raw = json.loads(local_path.read_text(encoding="utf-8"))
            updated = False
            for item in raw.get("accounts", []):
                if item.get("id") == account.id:
                    ad = item.setdefault("auth_data", {})
                    ad["access_token"] = new_access
                    ad["refresh_token"] = new_refresh
                    if new_id:
                        ad["id_token"] = new_id
                    if new_account_id:
                        ad["account_id"] = new_account_id
                    updated = True
                    break
            if updated:
                tmp = local_path.with_suffix(".json.warmup.tmp")
                tmp.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                os.replace(tmp, local_path)

    account.access_token = new_access
    account.refresh_token = new_refresh
    if new_id:
        account.id_token = new_id
    account.account_id = new_account_id

    # Always keep active ~/.codex/auth.json in sync if this is the active account
    codex_auth_path = pathlib.Path(cfg.codex_auth_file)
    if codex_auth_path.exists():
        try:
            active_raw = json.loads(codex_auth_path.read_text(encoding="utf-8"))
            active_tokens = active_raw.get("tokens") or {}
            if (active_tokens.get("account_id") == account.account_id and account.account_id) or account.source == "codex_auth":
                active_tokens["access_token"] = new_access
                active_tokens["refresh_token"] = new_refresh
                if new_id:
                    active_tokens["id_token"] = new_id
                active_raw["tokens"] = active_tokens
                active_raw["last_refresh"] = updated_auth_json.get("last_refresh") or now_iso
                tmp_auth = codex_auth_path.with_suffix(".json.warmup.tmp")
                tmp_auth.write_text(json.dumps(active_raw, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp_auth, codex_auth_path)
                logger.info("Synced refreshed token to active ~/.codex/auth.json for %s", account.label)
        except Exception as exc:
            logger.warning("Could not sync refreshed token to ~/.codex/auth.json: %s", exc)

    return True


def switch_active_account(cfg: AppConfig, account: SwitcherAccount, restart_desktop: bool = False, codex_exe: str | None = None) -> tuple[bool, str]:
    """Switch active Codex account in ~/.codex/auth.json (and sync codex-switcher if present)."""
    accounts_path = pathlib.Path(cfg.accounts_file)
    lock_path = pathlib.Path(cfg.switcher_lock_file)
    codex_auth_path = pathlib.Path(cfg.codex_auth_file)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")

    def _do_write():
        codex_auth_path.parent.mkdir(parents=True, exist_ok=True)
        auth_payload = account.to_auth_json()
        tmp_auth = codex_auth_path.with_suffix(".json.switch.tmp")
        tmp_auth.write_text(json.dumps(auth_payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_auth, codex_auth_path)

        if accounts_path.exists():
            try:
                raw = json.loads(accounts_path.read_text(encoding="utf-8"))
                matched_id = None
                for item in raw.get("accounts", []):
                    ad = item.get("auth_data") or {}
                    if item.get("id") == account.id or (account.account_id and ad.get("account_id") == account.account_id):
                        matched_id = item.get("id")
                        item["last_used_at"] = now_iso
                        break
                if matched_id:
                    raw["active_account_id"] = matched_id
                    tmp_acc = accounts_path.with_suffix(".json.switch.tmp")
                    tmp_acc.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    os.replace(tmp_acc, accounts_path)
            except Exception as exc:
                logger.debug("Optional codex-switcher sync skipped: %s", exc)

    if accounts_path.exists():
        with FileLock(lock_path, timeout_sec=15.0):
            _do_write()
    else:
        _do_write()

    logger.info("Switched active account to %s (%s)", account.label, account.id[:8])
    msg = f"Переключено на {account.masked_email}"

    if restart_desktop:
        rok, rmsg = restart_codex_desktop(codex_exe)
        msg += f" ({rmsg})" if rok else f" (не удалось перезапустить Codex: {rmsg})"
    return True, msg


def is_codex_desktop_running() -> bool:
    """Return True if OpenAI.Codex Desktop (ChatGPT.exe or its codex app-server) is running."""
    if os.name != "nt":
        return False
    try:
        ps = (
            "$p = Get-Process -ErrorAction SilentlyContinue | "
            "Where-Object { $_.Path -and $_.Path -like '*OpenAI.Codex*' -and $_.ProcessName -in @('ChatGPT','Codex','codex') }; "
            "if ($p) { 'YES' } else { 'NO' }"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        return "YES" in (proc.stdout or "")
    except Exception:
        return False


def stop_codex_desktop(wait_timeout_sec: float = 8.0) -> tuple[bool, str]:
    """Stop Codex Desktop (ChatGPT.exe and its bundled codex app-server/code-mode children) and wait for exit."""
    if os.name != "nt":
        return False, "поддерживается только на Windows"
    try:
        ps_stop = (
            "Get-Process -ErrorAction SilentlyContinue | "
            "Where-Object { $_.Path -and $_.Path -like '*OpenAI.Codex*' -and "
            "$_.ProcessName -in @('ChatGPT','Codex','codex','codex-code-mode-host','codex-computer-use-swift') } | "
            "Stop-Process -Force -ErrorAction SilentlyContinue"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_stop],
            capture_output=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        deadline = time.monotonic() + max(1.0, wait_timeout_sec)
        while time.monotonic() < deadline:
            if not is_codex_desktop_running():
                return True, "Codex Desktop закрыт"
            time.sleep(0.35)
        return True, "Codex Desktop остановлен"
    except Exception as exc:
        return False, str(exc)


def start_codex_desktop(codex_exe: str | None = None) -> tuple[bool, str]:
    """Launch Codex Desktop (OpenAI.Codex MSIX app)."""
    if os.name != "nt":
        return False, "поддерживается только на Windows"
    try:
        ps_pfn = "(Get-AppxPackage -Name 'OpenAI.Codex' | Sort-Object Version -Descending | Select-Object -First 1).PackageFamilyName"
        pfn_proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_pfn],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        pfn = (pfn_proc.stdout or "").strip()
        if pfn:
            subprocess.Popen(
                ["explorer.exe", f"shell:AppsFolder\\{pfn}!App"],
                creationflags=CREATE_NO_WINDOW,
            )
            return True, "Codex Desktop запущен"

        if codex_exe and pathlib.Path(codex_exe).exists():
            subprocess.Popen([codex_exe, "app"], creationflags=CREATE_NO_WINDOW)
            return True, "Codex Desktop запущен"
        return False, "OpenAI.Codex не найден"
    except Exception as exc:
        return False, str(exc)


def restart_codex_desktop(codex_exe: str | None = None) -> tuple[bool, str]:
    """Stop Codex Desktop cleanly, wait for exit, then relaunch so it picks up the new auth.json."""
    if os.name != "nt":
        return False, "поддерживается только на Windows"
    ok_stop, err_stop = stop_codex_desktop(wait_timeout_sec=8.0)
    if not ok_stop:
        return False, err_stop
    time.sleep(0.6)
    ok_start, msg_start = start_codex_desktop(codex_exe)
    if ok_start:
        return True, "Codex Desktop перезапущен"
    return False, msg_start


def import_from_codex_switcher(cfg: AppConfig) -> tuple[bool, str]:
    """Copy all accounts from ~/.codex-switcher/accounts.json into standalone accounts_local.json."""
    switcher_path = pathlib.Path(cfg.accounts_file)
    if not switcher_path.exists():
        return False, "Файл ~/.codex-switcher/accounts.json не найден."
    try:
        raw = json.loads(switcher_path.read_text(encoding="utf-8"))
        count = 0
        for item in raw.get("accounts", []):
            ad = item.get("auth_data") or {}
            if ad.get("access_token") and ad.get("refresh_token"):
                _save_to_local_store(cfg, ad, item.get("last_used_at"))
                count += 1
        return True, f"Импортировано профилей в автономное хранилище: {count}"
    except Exception as exc:
        return False, f"Ошибка импорта: {exc}"


def import_current_codex_auth(cfg: AppConfig) -> tuple[bool, str]:
    """Save the current active ~/.codex/auth.json into standalone accounts_local.json."""
    codex_auth = pathlib.Path(cfg.codex_auth_file)
    if not codex_auth.exists():
        return False, "Файл ~/.codex/auth.json не найден."
    try:
        raw = json.loads(codex_auth.read_text(encoding="utf-8"))
        tokens = raw.get("tokens") or {}
        if not tokens.get("access_token") or not tokens.get("refresh_token"):
            return False, "В ~/.codex/auth.json нет OAuth-токенов."
        acc = _save_to_local_store(cfg, tokens, raw.get("last_refresh"))
        return True, f"Текущий аккаунт {acc.masked_email} сохранён локально."
    except Exception as exc:
        return False, f"Ошибка: {exc}"

