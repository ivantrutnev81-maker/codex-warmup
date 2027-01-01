"""Windows autostart (Task Scheduler WITHOUT admin rights + HKCU Run registry tray mode)."""

from __future__ import annotations

import getpass
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

from .config import AppConfig, get_app_dir

TASK_NAME = "CodexWarmup"
REG_RUN_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
REG_VALUE_NAME = "CodexWarmup"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _decode_win_output(data: bytes | None) -> str:
    if not data:
        return ""
    for enc in ("cp866", "cp1251", "utf-8"):
        try:
            return data.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace").strip()


def _current_user_id() -> str:
    domain = os.environ.get("USERDOMAIN", "").strip()
    user = getpass.getuser().strip()
    return f"{domain}\\{user}" if domain else user


def _xml_escape(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _find_pythonw() -> str:
    exe = pathlib.Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    if pythonw.exists():
        return str(pythonw)
    found = shutil.which("pythonw")
    if found:
        return found
    return str(exe)


def _get_launch_command(
    cfg: AppConfig,
    config_path: pathlib.Path | None = None,
    for_tray: bool = False,
) -> tuple[str, str, str]:
    """Return (executable, arguments, working_dir)."""
    app_dir = get_app_dir()
    is_frozen = bool(getattr(sys, "frozen", False))

    if for_tray:
        if is_frozen:
            command = str(pathlib.Path(sys.executable).resolve())
            base_args = "--minimized"
        else:
            command = _find_pythonw()
            script = str(app_dir / "warmup.py")
            base_args = f'"{script}" gui --minimized'
    else:
        if is_frozen:
            command = str(pathlib.Path(sys.executable).resolve())
            base_args = "daemon" if cfg.mode == "daemon" else "tick --wait-network"
        else:
            command = _find_pythonw()
            script = str(app_dir / "warmup.py")
            base_args = f'"{script}" daemon' if cfg.mode == "daemon" else f'"{script}" tick --wait-network'

    if config_path:
        base_args += f' --config "{config_path}"'

    return command, base_args, str(app_dir)


def _has_registry_autostart() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, REG_VALUE_NAME)
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def _has_task_scheduler_autostart() -> bool:
    if os.name != "nt":
        return False
    try:
        proc = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME],
            capture_output=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        return proc.returncode == 0
    except Exception:
        return False


def get_autostart_status() -> tuple[bool, str]:
    """Check whether Task Scheduler or HKCU Run autostart is currently active."""
    if os.name != "nt":
        return False, "Не поддерживается"
    has_task = _has_task_scheduler_autostart()
    has_reg = _has_registry_autostart()
    if has_task and has_reg:
        return True, "Планировщик Windows + Трей"
    if has_task:
        return True, "Планировщик Windows (тихий фон)"
    if has_reg:
        return True, "Автозагрузка Windows (в трей)"
    return False, "Выключен"


def _set_registry_autostart(cfg: AppConfig, config_path: pathlib.Path | None = None) -> tuple[bool, str]:
    import winreg

    command, args, _ = _get_launch_command(cfg, config_path, for_tray=True)
    cmd_line = f'"{command}" {args}'.strip()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, REG_VALUE_NAME, 0, winreg.REG_SZ, cmd_line)
        return True, "Автозапуск включён (автозагрузка Windows → свёрнуто в трей)."
    except OSError as exc:
        return False, f"Ошибка записи в реестр HKCU\\Run: {exc}"


def _remove_registry_autostart() -> None:
    if os.name != "nt":
        return
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, REG_VALUE_NAME)
    except OSError:
        pass


def _install_task_scheduler(cfg: AppConfig, config_path: pathlib.Path | None = None) -> tuple[bool, str]:
    command, args, work_dir = _get_launch_command(cfg, config_path, for_tray=False)
    interval_min = max(1, int(round(cfg.check_interval_sec / 60)))
    delay_sec = max(0, int(cfg.startup_delay_sec))
    user_id = _xml_escape(_current_user_id())

    if cfg.mode == "daemon":
        triggers_xml = f"""
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user_id}</UserId>
      <Delay>PT{delay_sec}S</Delay>
    </LogonTrigger>"""
        exec_limit = "PT0S"
    else:
        triggers_xml = f"""
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user_id}</UserId>
      <Delay>PT{delay_sec}S</Delay>
    </LogonTrigger>
    <TimeTrigger>
      <Repetition>
        <Interval>PT{interval_min}M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>"""
        exec_limit = "PT10M"

    xml_content = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Automatically warm up 5-hour ChatGPT Plus/Codex limit windows via isolated Codex CLI.</Description>
  </RegistrationInfo>
  <Triggers>{triggers_xml}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user_id}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>true</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>{exec_limit}</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{_xml_escape(command)}</Command>
      <Arguments>{_xml_escape(args)}</Arguments>
      <WorkingDirectory>{_xml_escape(work_dir)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""
    with tempfile.NamedTemporaryFile("w", suffix=".xml", encoding="utf-16", delete=False) as tf:
        tf.write(xml_content)
        xml_path = tf.name

    try:
        proc = subprocess.run(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F"],
            capture_output=True,
            timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode == 0:
            return True, f"Автозапуск включён: Планировщик Windows (интервал {interval_min} мин, без прав админа)."
        err = _decode_win_output(proc.stderr) or _decode_win_output(proc.stdout) or f"код {proc.returncode}"
        return False, err
    finally:
        try:
            os.remove(xml_path)
        except OSError:
            pass


def _remove_task_scheduler() -> tuple[bool, str]:
    proc = subprocess.run(
        ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
        capture_output=True,
        timeout=20,
        creationflags=CREATE_NO_WINDOW,
    )
    if proc.returncode == 0:
        return True, "Задача Планировщика удалена."
    out = _decode_win_output(proc.stderr) or _decode_win_output(proc.stdout)
    if "cannot find" in out.lower() or "не удается найти" in out.lower():
        return True, "Задача Планировщика не была установлена."
    return False, out or f"код {proc.returncode}"


def install_autostart(cfg: AppConfig, config_path: pathlib.Path | None = None) -> tuple[bool, str]:
    """Install autostart using the configured method (with automatic fallback to HKCU Run)."""
    if os.name != "nt":
        return False, "Автозапуск поддерживается только на Windows."

    method = (cfg.autostart_method or "task_scheduler").lower()
    if method == "registry_tray":
        _remove_task_scheduler()
        return _set_registry_autostart(cfg, config_path)

    # Primary: Task Scheduler with explicit UserId (works without Admin!)
    _remove_registry_autostart()
    ok, msg = _install_task_scheduler(cfg, config_path)
    if ok:
        return True, msg

    # Automatic fallback to HKCU Run so user is never stuck
    reg_ok, reg_msg = _set_registry_autostart(cfg, config_path)
    if reg_ok:
        return True, f"Планировщик отклонил ({msg}), поэтому включена автозагрузка через HKCU\\Run (в трей)."
    return False, f"Ошибка Планировщика: {msg}. Запасной способ также не сработал: {reg_msg}"


def uninstall_autostart() -> tuple[bool, str]:
    """Remove both Task Scheduler job and HKCU Run entry."""
    if os.name != "nt":
        return False, "Автозапуск поддерживается только на Windows."
    _remove_registry_autostart()
    ok, msg = _remove_task_scheduler()
    if ok:
        return True, "Автозапуск полностью отключён."
    return False, msg
