<div align="center">

<img src="assets/icon.png" alt="Codex Warmup Logo" width="88" height="88" />

# Codex Warmup

**Полноценный локальный клиент Codex Desktop с встроенным чатом, автономным переключателем аккаунтов ChatGPT Plus, автопрогревом 5-часовых окон и ночным кодингом**

[![Latest Release](https://img.shields.io/github/v/release/ivantrutnev81-maker/codex-warmup?style=for-the-badge&color=ececec&labelColor=212121)](https://github.com/ivantrutnev81-maker/codex-warmup/releases/latest)
[![Platform](https://img.shields.io/badge/Windows-10%20%2F%2011-212121?style=for-the-badge&logo=windows11&logoColor=white)](https://github.com/ivantrutnev81-maker/codex-warmup/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.10+-212121?style=for-the-badge&logo=python&logoColor=white)](#сборка-из-исходников)
[![License](https://img.shields.io/badge/License-MIT-212121?style=for-the-badge)](LICENSE)

<br />

<a href="https://github.com/ivantrutnev81-maker/codex-warmup/releases/latest">
  <img src="https://img.shields.io/badge/⬇%20Скачать%20CodexWarmup.exe-Portable%20Windows-1e4273?style=for-the-badge" alt="Скачать CodexWarmup.exe" />
</a>

</div>

---

## Что умеет Codex Warmup v3.0

Один портативный `.exe` в матовом стиле **Codex Desktop** объединяет **четыре инструмента**:

1. **Встроенный полноценный Чат-клиент с авто-сменой аккаунта при лимите**
   - Читает и продолжает все ваши существующие чаты Codex Desktop (сгруппированы по папкам проектов слева, с поиском, архивированием и удалением) и создаёт новые чаты в выбранной папке проекта.
   - Полный Markdown с блоками кода и кнопкой копирования, сворачиваемые выполненные команды (`>_`), цветные диффы файлов (`±`), вызовы MCP-тулов, веб-поиск, размышления, галереи изображений с полноэкранным просмотром.
   - Прикрепление картинок кнопкой `+`, перетаскиванием (Drag & Drop) и **вставкой скриншотов из буфера (`Ctrl+V`)**.
   - Выбор доступа (`Полный доступ` / `Рабочая папка` / `Только чтение`), модели, уровня рассуждений (`persistent`, `ultra`, `max` и др.) и аккаунта прямо в поле ввода.
   - **⚡ Бесшовная авто-смена при лимите:** если во время работы у аккаунта закончилось 5-часовое окно — клиент сам переключается на следующий свободный аккаунт и продолжает **тот же чат** (`"продолжай"`).
2. **Автопрогрев 5-часовых окон** — отслеживает реальное время сброса (`resetsAt`) каждого аккаунта, отправляет невидимое `"привет"` на лёгкой модели (`gpt-5.6-luna`, `0%` квоты, `--ephemeral`) и перезапускает окна через 30–90 секунд после обнуления.
3. **Автономная замена Codex Switcher** — добавление аккаунтов через официальный `codex login`, мгновенное переключение, кнопка **«Лучший»**, автопереключение при `< 10%` и импорт профилей из `codex-switcher` в 1 клик (сам `codex-switcher` больше не обязателен).
4. **Ночной кодинг (Эстафета чата)** — оставляете ПК кодить до утра: эстафета перехватывает чат, переключает аккаунты по очереди, ждёт сброс если на всех аккаунтах кончился лимит (не тратя ходы и не усыпляя ПК благодаря **Keep-Awake**), и открывает Codex Desktop обратно по завершении.

---

## Интерфейс в стиле Codex Desktop

<div align="center">

### Встроенный Чат с Markdown, диффами и авто-сменой аккаунта
<img src="docs/screenshot-chat.png" alt="Встроенный чат Codex Warmup" width="860" />

<br />

### Аккаунты и 5-часовые окна
<img src="docs/screenshot-accounts.png" alt="Аккаунты и лимиты" width="860" />

<br />

| Ночной кодинг (Эстафета чата) | Минималистичные настройки |
| :---: | :---: |
| <img src="docs/screenshot-relay.png" alt="Ночной кодинг" width="420" /> | <img src="docs/screenshot-settings.png" alt="Настройки" width="420" /> |

</div>

---

## Быстрый старт (Portable `.exe`)

1. Откройте [**Releases**](https://github.com/ivantrutnev81-maker/codex-warmup/releases/latest) и скачайте **`CodexWarmup.exe`**.
2. Положите файл в любую удобную папку (например, `D:\Tools\CodexWarmup\`) и запустите.
3. Все файлы (`config.json`, `accounts_local.json`, `state.json`, `logs\warmup.log`) хранятся **рядом с `.exe`**.
4. Ваш активный аккаунт и все чаты Codex подхватятся автоматически — дополнительные аккаунты добавляются кнопкой **`+ Добавить`**.
5. Включите тумблер **«Автозапуск»** (работает **без прав администратора**) и при необходимости **«Не усыплять ПК»** внизу слева.

---

## Сборка из исходников и CLI

Требования: **Windows 10/11**, **Python 3.10+**, установленный **Codex Desktop** (`OpenAI.Codex` — `codex.exe` находится автоматически) или `codex` CLI в `PATH`.

```powershell
git clone https://github.com/ivantrutnev81-maker/codex-warmup.git
cd codex-warmup
pip install -r requirements.txt

# Запуск графического интерфейса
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

---

## Безопасность

- Все токены хранятся **исключительно локально** на вашем ПК и автоматически скрываются в логах (`RedactingFilter` вырезает JWT, токены и полные email).
- Не используется браузерная автоматизация и обход защит — работа идёт исключительно через официальный `codex.exe`.
- Релизный `CodexWarmup.exe` собирается прозрачно прямо из исходников через [GitHub Actions](.github/workflows/release.yml) с публикацией `SHA256SUMS.txt`.

---

## Лицензия

[MIT License](LICENSE)
