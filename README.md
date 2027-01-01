# Codex Warmup

Портативная локальная утилита для Windows в стиле **Codex Desktop** — полноценный **менеджер и переключатель аккаунтов ChatGPT Plus**, **автопрогрев 5-часовых окон** и **ночной авто-кодинг (эстафета чата между аккаунтами)**.

> **Codex Switcher больше не обязателен!** Приложение работает полностью автономно (встроенный официальный вход `codex login`, переключение профилей, автопереключение на лучший аккаунт и мягкий перезапуск Codex Desktop). Если у вас уже установлен `codex-switcher`, его аккаунты подхватятся автоматически и при желании импортируются в 1 клик.

## Возможности

- **Полная замена Codex Switcher (автономно):**
  - Встроенное добавление аккаунтов кнопкой **«+ Добавить»** (через официальный `codex login` в изолированном `CODEX_HOME`) + автоматический подхват активного `~/.codex/auth.json` и профилей `codex-switcher`.
  - Мгновенное переключение активного аккаунта в 1 клик + кнопка **«Лучший»** (выбирает профиль с максимальным остатком 5ч лимита).
  - Опциональный автоматический перезапуск **Codex Desktop** при смене аккаунта и автопереключение, если на активном аккаунте осталось < 10%.
  - Кнопка импорта профилей из `codex-switcher` в локальное хранилище `accounts_local.json`.
- **Автопрогрев 5-часовых окон:**
  - Проверяет реальные лимиты (`primary` 5ч / `secondary` 7д) через официальный `codex app-server --stdio` в изолированном временном `CODEX_HOME`.
  - Отправляет минимальное сообщение (`"привет"`) через `codex exec --ephemeral --ignore-user-config --ignore-rules --sandbox read-only` на лёгкой модели (`gpt-5.6-luna`, `effort=low`) — **не трогает активную сессию Codex Desktop и не засоряет историю чатов**.
  - Считывает реальный `resetsAt` и перезапускает окно через 30–90 секунд после обнуления.
  - Синхронизирует обновлённые refresh-токены обратно в хранилище профилей и `~/.codex/auth.json`.
  - При `401` / слетевшей авторизации ставит аккаунт на паузу и присылает уведомление Windows.
- **Ночной кодинг (Эстафета чата):**
  - Выбираете чат Codex Desktop, пишете сообщение (`"продолжай"`), порядок аккаунтов и время остановки (`08:00`).
  - Когда текущий ход завершается или упирается в лимит, утилита переключает аккаунт на следующий свободный и продолжает **этот же чат** через `codex exec resume`.
  - Встроенный **Keep-Awake** не даёт Windows засыпать во время ночного кодинга + `auto-review`.
- **Интерфейс в стиле Codex Desktop (WebView2) + системный трей:**
  - Матовая тёмная тема (`#161616`), круговой индикатор лимита, живой обратный отсчёт, раскрытие полной почты по клику (в логах на диске почты и токены всегда скрыты).
  - Автозапуск в Windows **без прав администратора** (Планировщик заданий с `UserId` + `StartWhenAvailable` после сна, либо автозагрузка в системный трей через `HKCU\Run`).

## Быстрый старт

1. Скачайте `CodexWarmup.exe` из раздела **Releases** (или соберите из исходников) и запустите из любой папки.
2. Все настройки (`config.json`), локальные профили (`accounts_local.json`), состояние (`state.json`) и логи (`logs/warmup.log`) хранятся рядом с `.exe`.

## Запуск из исходников и сборка `.exe`

Требования: Windows 10/11, Python 3.10+, установленный **Codex Desktop** (`OpenAI.Codex` или `codex` в `PATH`).

```powershell
# Установка зависимостей
pip install -r requirements.txt

# Запуск графической оболочки
python warmup.py

# Консольные команды
python warmup.py status
python warmup.py run-now --dry-run
python warmup.py run-now
python warmup.py install-autostart
python warmup.py uninstall-autostart
```

### Сборка портативного `CodexWarmup.exe`

```powershell
python -m PyInstaller --noconfirm --clean --onefile --windowed `
  --name CodexWarmup `
  --icon "assets\icon.ico" `
  --add-data "assets\icon.ico;assets" `
  --add-data "codex_warmup\web\index.html;codex_warmup\web" `
  --collect-all webview `
  --collect-all pythonnet `
  --collect-all clr_loader `
  --collect-submodules pystray `
  --hidden-import pystray._win32 `
  --exclude-module numpy `
  --exclude-module scipy `
  --exclude-module pandas `
  --exclude-module matplotlib `
  --exclude-module tkinter `
  warmup.py
```

## Безопасность

- Локальные секреты (`~/.codex/auth.json`, `accounts_local.json`, `~/.codex-switcher/accounts.json`) **никогда не покидают ваш ПК** и автоматически скрываются в логах (`RedactingFilter` вырезает JWT, токены и полные email).
- Работает исключительно через официальный Codex CLI без браузерной автоматизации и обхода защит.
