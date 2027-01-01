"""Persistent state.json storage for per-account warmup tracking."""

from __future__ import annotations

import json
import os
import pathlib
from dataclasses import asdict, dataclass
from typing import Any


@dataclass
class AccountState:
    account_id: str
    label: str = ""
    status: str = "unknown"  # ok | paused_auth | weekly_exhausted | error_backoff | disabled
    window_active: bool = False
    primary_used_percent: int | None = None
    primary_reset_at: int | None = None
    secondary_used_percent: int | None = None
    secondary_reset_at: int | None = None
    last_probe_at: float | None = None
    last_ping_at: float | None = None
    last_ping_model: str | None = None
    next_check_at: float | None = None
    error_count: int = 0
    last_error: str | None = None
    paused: bool = False


class StateStore:
    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self.accounts: dict[str, AccountState] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self.accounts = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            accs = raw.get("accounts") or {}
            loaded: dict[str, AccountState] = {}
            for acc_id, data in accs.items():
                if isinstance(data, dict):
                    loaded[acc_id] = AccountState(
                        account_id=acc_id,
                        label=str(data.get("label") or ""),
                        status=str(data.get("status") or "unknown"),
                        window_active=bool(data.get("window_active", False)),
                        primary_used_percent=data.get("primary_used_percent"),
                        primary_reset_at=data.get("primary_reset_at"),
                        secondary_used_percent=data.get("secondary_used_percent"),
                        secondary_reset_at=data.get("secondary_reset_at"),
                        last_probe_at=data.get("last_probe_at"),
                        last_ping_at=data.get("last_ping_at"),
                        last_ping_model=data.get("last_ping_model"),
                        next_check_at=data.get("next_check_at"),
                        error_count=int(data.get("error_count", 0)),
                        last_error=data.get("last_error"),
                        paused=bool(data.get("paused", False)),
                    )
            self.accounts = loaded
        except Exception:
            self.accounts = {}

    def get(self, account_id: str, label: str = "") -> AccountState:
        st = self.accounts.get(account_id)
        if st is None:
            st = AccountState(account_id=account_id, label=label)
            self.accounts[account_id] = st
        elif label:
            st.label = label
        return st

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "version": 1,
            "accounts": {k: asdict(v) for k, v in self.accounts.items()},
        }
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)
