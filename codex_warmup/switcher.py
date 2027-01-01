"""Integration with codex-switcher accounts.json and safe token synchronization."""

from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
from dataclasses import dataclass
from typing import Any

from .config import AppConfig
from .lock import FileLock
from .security import mask_email

logger = logging.getLogger("codex_warmup.switcher")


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


def _match_override(cfg: AppConfig, acc_id: str, email: str, masked: str):
    """Look up an account override by exact id, id prefix, email, or masked email."""
    for key, ov in cfg.accounts.items():
        k = key.strip().lower()
        if (
            k == acc_id.lower()
            or acc_id.lower().startswith(k)
            or k == email.lower()
            or k == masked.lower()
        ):
            return ov
    return None


def load_accounts(cfg: AppConfig) -> list[SwitcherAccount]:
    """Load accounts from codex-switcher accounts.json."""
    path = pathlib.Path(cfg.accounts_file)
    if not path.exists():
        raise FileNotFoundError(f"codex-switcher accounts file not found: {path}")

    raw = json.loads(path.read_text(encoding="utf-8"))
    active_id = raw.get("active_account_id")
    accounts: list[SwitcherAccount] = []

    for item in raw.get("accounts", []):
        ad = item.get("auth_data") or {}
        acc_id = str(item.get("id", ""))
        email = str(item.get("email") or item.get("name") or "")
        masked = mask_email(email)

        if not ad.get("access_token") or not ad.get("refresh_token"):
            logger.warning("Skipping account %s (%s): incomplete auth_data", acc_id[:8], masked)
            continue

        override = _match_override(cfg, acc_id, email, masked)
        if override is not None:
            enabled = override.enabled
            label = override.label or masked
        else:
            enabled = cfg.auto_discover_accounts
            label = masked

        accounts.append(
            SwitcherAccount(
                id=acc_id,
                email=email,
                masked_email=masked,
                label=label,
                plan_type=str(item.get("plan_type") or "unknown"),
                auth_mode=str(item.get("auth_mode") or "unknown"),
                account_id=str(ad.get("account_id") or ""),
                id_token=str(ad.get("id_token") or ""),
                access_token=str(ad.get("access_token") or ""),
                refresh_token=str(ad.get("refresh_token") or ""),
                last_used_at=item.get("last_used_at"),
                is_active_in_switcher=(acc_id == active_id),
                enabled=enabled,
            )
        )

    return accounts


def sync_refreshed_tokens(
    cfg: AppConfig,
    account: SwitcherAccount,
    updated_auth_json: dict[str, Any],
) -> bool:
    """Sync refreshed OAuth tokens back to codex-switcher accounts.json (and active auth.json if matched).

    Returns True if any token actually changed and was persisted.
    """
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
        "Detected refreshed OAuth tokens for %s (%s); syncing back to codex-switcher",
        account.label,
        account.id[:8],
    )

    accounts_path = pathlib.Path(cfg.accounts_file)
    lock_path = pathlib.Path(cfg.switcher_lock_file)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")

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

    # Update in-memory copy
    account.access_token = new_access
    account.refresh_token = new_refresh
    if new_id:
        account.id_token = new_id
    account.account_id = new_account_id

    # If this account is currently active in ~/.codex/auth.json, keep it in sync too
    # so the user's Codex Desktop session does not hold a stale refresh token.
    codex_auth_path = pathlib.Path(cfg.codex_auth_file)
    if codex_auth_path.exists():
        try:
            active_raw = json.loads(codex_auth_path.read_text(encoding="utf-8"))
            active_tokens = active_raw.get("tokens") or {}
            if active_tokens.get("account_id") == account.account_id and account.account_id:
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
