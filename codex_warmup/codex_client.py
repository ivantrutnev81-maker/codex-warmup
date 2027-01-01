"""Isolated Codex CLI runner for rate-limit probes and ephemeral warmup pings."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any

from .config import AppConfig
from .security import redact_text
from .switcher import SwitcherAccount, sync_refreshed_tokens

logger = logging.getLogger("codex_warmup.codex_client")

AUTH_ERROR_MARKERS = (
    "401",
    "unauthorized",
    "invalid_grant",
    "refresh_token",
    "token expired",
    "not logged in",
    "sign in",
    "re-authenticate",
    "authentication",
    "account_suspended",
    "forbidden",
    "403",
)

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


@dataclass
class WindowInfo:
    used_percent: int
    window_duration_mins: int
    resets_at: int | None


@dataclass
class RateLimitSnapshot:
    ok: bool
    primary: WindowInfo | None = None
    secondary: WindowInfo | None = None
    plan_type: str | None = None
    auth_error: bool = False
    error_message: str | None = None
    token_refreshed: bool = False


@dataclass
class PingResult:
    ok: bool
    auth_error: bool = False
    error_message: str | None = None
    token_refreshed: bool = False
    response_preview: str | None = None
    duration_sec: float = 0.0


def _is_auth_error(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in AUTH_ERROR_MARKERS)


def find_codex_exe(configured_path: str = "auto") -> str:
    """Resolve codex.exe from explicit config, PATH, or installed OpenAI.Codex MSIX package."""
    if configured_path and configured_path.lower() != "auto":
        p = pathlib.Path(configured_path)
        if p.exists():
            return str(p)
        raise FileNotFoundError(f"Configured codex_exe not found: {configured_path}")

    in_path = shutil.which("codex")
    if in_path:
        return in_path

    # Query MSIX package install location (survives Codex Desktop auto-updates)
    if os.name == "nt":
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "(Get-AppxPackage -Name 'OpenAI.Codex' | Sort-Object Version -Descending | Select-Object -First 1).InstallLocation",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=CREATE_NO_WINDOW,
            )
            install_loc = proc.stdout.strip()
            if install_loc:
                candidate = pathlib.Path(install_loc) / "app" / "resources" / "codex.exe"
                if candidate.exists():
                    return str(candidate)
        except Exception as exc:
            logger.debug("Get-AppxPackage lookup failed: %s", exc)

        # Fallback glob in WindowsApps
        winapps = pathlib.Path(r"C:\Program Files\WindowsApps")
        if winapps.exists():
            matches = sorted(winapps.glob("OpenAI.Codex_*/app/resources/codex.exe"), reverse=True)
            if matches:
                return str(matches[0])

    raise FileNotFoundError(
        "Could not locate codex.exe. Install Codex CLI or Codex Desktop, or set 'codex_exe' in config.json."
    )


def _check_and_sync_temp_auth(
    cfg: AppConfig,
    account: SwitcherAccount,
    auth_file: pathlib.Path,
) -> bool:
    if not auth_file.exists():
        return False
    try:
        updated = json.loads(auth_file.read_text(encoding="utf-8"))
        return sync_refreshed_tokens(cfg, account, updated)
    except Exception as exc:
        logger.warning("Failed to inspect temp auth.json for %s: %s", account.label, exc)
        return False


def probe_rate_limits(
    cfg: AppConfig,
    codex_exe: str,
    account: SwitcherAccount,
) -> RateLimitSnapshot:
    """Read primary (5h) and secondary (7d) rate limits via codex app-server in isolated CODEX_HOME."""
    with tempfile.TemporaryDirectory(prefix="codex_warmup_probe_") as tmp_dir:
        tmp_path = pathlib.Path(tmp_dir)
        auth_file = tmp_path / "auth.json"
        auth_file.write_text(json.dumps(account.to_auth_json()), encoding="utf-8")

        env = os.environ.copy()
        env["CODEX_HOME"] = str(tmp_path)

        proc = subprocess.Popen(
            [codex_exe, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )

        response_holder: dict[str, Any] = {}
        stderr_lines: list[str] = []

        def _read_stdout():
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == 2:
                    response_holder["msg"] = msg
                    return

        def _read_stderr():
            assert proc.stderr is not None
            for line in proc.stderr:
                stderr_lines.append(line.rstrip())

        t_out = threading.Thread(target=_read_stdout, daemon=True)
        t_err = threading.Thread(target=_read_stderr, daemon=True)
        t_out.start()
        t_err.start()

        try:
            assert proc.stdin is not None
            reqs = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "codex-warmup", "version": "1.0.0"}},
                },
                {"jsonrpc": "2.0", "method": "initialized", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}},
            ]
            for r in reqs:
                proc.stdin.write(json.dumps(r) + "\n")
            proc.stdin.flush()

            t_out.join(timeout=cfg.probe_timeout_sec)
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            t_err.join(timeout=1)

        token_refreshed = _check_and_sync_temp_auth(cfg, account, auth_file)

        msg = response_holder.get("msg")
        stderr_text = redact_text("\n".join(stderr_lines[-10:]))

        if not msg:
            err = f"Timed out or no response from codex app-server ({stderr_text or 'no stderr'})"
            return RateLimitSnapshot(
                ok=False,
                auth_error=_is_auth_error(err),
                error_message=err,
                token_refreshed=token_refreshed,
            )

        if "error" in msg and msg["error"]:
            err_str = redact_text(json.dumps(msg["error"], ensure_ascii=False))
            return RateLimitSnapshot(
                ok=False,
                auth_error=_is_auth_error(err_str),
                error_message=err_str,
                token_refreshed=token_refreshed,
            )

        result = msg.get("result") or {}
        rl = result.get("rateLimits") or {}
        prim_raw = rl.get("primary")
        sec_raw = rl.get("secondary")

        primary = (
            WindowInfo(
                used_percent=int(prim_raw.get("usedPercent", 0)),
                window_duration_mins=int(prim_raw.get("windowDurationMins", 300)),
                resets_at=int(prim_raw["resetsAt"]) if prim_raw.get("resetsAt") is not None else None,
            )
            if isinstance(prim_raw, dict)
            else None
        )
        secondary = (
            WindowInfo(
                used_percent=int(sec_raw.get("usedPercent", 0)),
                window_duration_mins=int(sec_raw.get("windowDurationMins", 10080)),
                resets_at=int(sec_raw["resetsAt"]) if sec_raw.get("resetsAt") is not None else None,
            )
            if isinstance(sec_raw, dict)
            else None
        )

        return RateLimitSnapshot(
            ok=True,
            primary=primary,
            secondary=secondary,
            plan_type=rl.get("planType"),
            token_refreshed=token_refreshed,
        )


def send_warmup_ping(
    cfg: AppConfig,
    codex_exe: str,
    account: SwitcherAccount,
) -> PingResult:
    """Send a minimal ephemeral message via codex exec in an isolated temporary CODEX_HOME."""
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="codex_warmup_ping_") as tmp_dir:
        tmp_path = pathlib.Path(tmp_dir)
        auth_file = tmp_path / "auth.json"
        auth_file.write_text(json.dumps(account.to_auth_json()), encoding="utf-8")

        work_dir = tmp_path / "work"
        work_dir.mkdir(exist_ok=True)

        env = os.environ.copy()
        env["CODEX_HOME"] = str(tmp_path)

        cmd = [
            codex_exe,
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--model",
            cfg.model,
            "--reasoning-summary",
            "none",
            "--verbosity",
            "low",
            "--no-read-memories",
            "--no-subagents",
            "--json",
            "-C",
            str(work_dir),
        ]
        if cfg.reasoning_effort:
            cmd.extend(["--effort", cfg.reasoning_effort])
        cmd.append(cfg.ping_text)

        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=cfg.ping_timeout_sec,
                env=env,
                creationflags=CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            token_refreshed = _check_and_sync_temp_auth(cfg, account, auth_file)
            return PingResult(
                ok=False,
                error_message=f"codex exec timed out after {cfg.ping_timeout_sec}s",
                token_refreshed=token_refreshed,
                duration_sec=round(time.monotonic() - started, 2),
            )

        token_refreshed = _check_and_sync_temp_auth(cfg, account, auth_file)
        duration = round(time.monotonic() - started, 2)

        # Parse JSONL output for assistant message or error events
        response_preview = None
        event_errors: list[str] = []
        for raw_line in (proc.stdout or "").splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                ev = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            ev_type = str(ev.get("type") or "")
            if ev_type in ("error", "turn.failed"):
                msg = ev.get("message") or (ev.get("error") or {}).get("message") or str(ev)
                event_errors.append(str(msg))
            elif ev_type == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") in ("agent_message", "message"):
                    txt = item.get("text") or ""
                    if txt:
                        response_preview = txt.strip()[:80]

        if proc.returncode == 0 and not event_errors:
            return PingResult(
                ok=True,
                token_refreshed=token_refreshed,
                response_preview=response_preview,
                duration_sec=duration,
            )

        combined_err = redact_text(
            " | ".join(event_errors) or (proc.stderr or "").strip()[-400:] or f"exit code {proc.returncode}"
        )
        return PingResult(
            ok=False,
            auth_error=_is_auth_error(combined_err),
            error_message=combined_err,
            token_refreshed=token_refreshed,
            duration_sec=duration,
        )
