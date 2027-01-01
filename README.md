# Codex Warmup

Портативная локальная утилита для Windows в стиле **Codex Desktop** для автоматического запуска («прогрева») 5-часовых окон лимитов на аккаунтах ChatGPT Plus из **Codex Switcher** и **ночного авто-кодинга (эстафеты чата между аккаунтами)**.

## Возможности

- **Автопрогрев 5-часовых окон:**
  - Автоматически подхватывает профили из `~/.codex-switcher/accounts.json`.
  - Перед пингом проверяет реальные лимиты (`primary` 5ч / `secondary` 7д) через официальный `codex app-server --stdio` в изолированном временном `CODEX_HOME`.
  - Отправляет минимальное сообщение (`"привет"`) через `codex exec --ephemeral --ignore-user-config --ignore-rules --sandbox read-only` на лёгкой модели (`gpt-5.6-luna`, `effort=low`) — **не трогает активную сессию Codex Desktop и не засоряет историю чатов**.
  - Отслеживает реальный `resetsAt` и перезапускает окно через 30–90 секунд после обнуления.
  - Безопасно синхронизирует обновлённые refresh-токены обратно в `accounts.json` под блокировкой `provider-accounts.lock`.
  - Ставит аккаунт на паузу при `401`/слетевшем входе и отправляет уведомление Windows.
- **Ночной кодинг (Эстафета чата):**
  - Выбираете существующий чат из Codex Desktop, задаёте промпт (например, `"продолжай"`), очередь аккаунтов и время остановки (например, `08:00`).
  - Когда текущий ход завершается или упирается в лимит, утилита переключает аккаунт на следующий со свободным лимитом и продолжает **этот же чат** через `codex exec resume`.
  - Поддерживает **Keep-Awake** (не даёт Windows засыпать во время ночного кодинга) и `auto-review`.
- **Минималистичный интерфейс в стиле Codex Desktop (WebView2) + системный трей:**
  - Матовая тёмная тема, живой обратный отсчёт до сброса, отображение остатка лимитов (как в Codex), раскрытие полной почты по клику (в логах на диске почты и токены всегда скрыты).
  - Автозапуск в Windows **без прав администратора** (Планировщик заданий с явным `UserId` + `StartWhenAvailable` после сна, либо автозагрузка в системный трей через `HKCU\Run`).

## Быстрый старт (Portable `.exe`)

Скачайте `CodexWarmup.exe` из раздела **Releases** (или соберите из исходников) и запустите из любой папки.
Все настройки (`config.json`), состояние (`state.json`) и логи (`logs/warmup.log`) сохраняются рядом с `.exe`.

## Запуск из исходников и сборка `.exe`

Требования: Windows 10/11, Python 3.10+, установленные **Codex Desktop** (`OpenAI.Codex` или `codex` в `PATH`) и **Codex Switcher**.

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

- Локальные секреты (`~/.codex/auth.json`, `~/.codex-switcher/accounts.json`) **никогда не отправляются третьим сторонам** и не попадают в логи (встроенный `RedactingFilter` скрывает JWT, токены и полные email).
- Утилита не использует браузерную автоматизацию и не обходит антибот-защиту — работает исключительно через официальный Codex CLI.
