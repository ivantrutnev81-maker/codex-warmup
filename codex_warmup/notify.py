"""Best-effort Windows Toast notifications via PowerShell (zero external dependencies)."""

from __future__ import annotations

import logging
import os
import subprocess

from .config import AppConfig
from .security import redact_text

logger = logging.getLogger("codex_warmup.notify")

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def send_toast(cfg: AppConfig, title: str, message: str, is_error: bool = False) -> None:
    """Display a Windows toast notification if enabled in config."""
    if os.name != "nt" or not cfg.notifications.enabled:
        return
    if is_error and not cfg.notifications.on_error:
        return
    if not is_error and not cfg.notifications.on_warmup:
        return

    safe_title = _xml_escape(redact_text(title))
    safe_msg = _xml_escape(redact_text(message))

    ps_script = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml("<toast><visual><binding template='ToastText02'><text id='1'>{safe_title}</text><text id='2'>{safe_msg}</text></binding></visual></toast>")
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('CodexWarmup')
$notifier.Show($toast)
"""
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
            capture_output=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        logger.debug("Toast notification failed (non-fatal): %s", exc)
