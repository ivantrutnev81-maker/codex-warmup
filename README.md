<div align="center">

<img src="assets/icon.png" alt="Codex Warmup Logo" width="88" height="88" />

# Codex Warmup

**Автономный переключатель аккаунтов ChatGPT Plus, автопрогрев 5-часовых окон и ночной кодинг для Windows в стиле Codex Desktop**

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

## Зачем это нужно

На тарифах ChatGPT Plus / Codex **5-часовое окно лимита не запускается само** после обнуления — отсчёт стартует только после первого сообщения.  
**Codex Warmup** решает сразу три задачи в одном лёгком портативном `.exe`:

1. **Автопрогрев 5-часовых окон** — отслеживает реальное время сброса (`resetsAt`) для каждого аккаунта, отправляет минимальное невидимое `"привет"` на лёгкой модели (`gpt-5.6-luna`, тратит `0%` квоты) и автоматически перезапускает окно через 30–90 секунд после обнуления.
2. **Полная замена Codex Switcher (автономно)** — встроенный официальный вход `codex login`, мгновенное переключение аккаунтов, кнопка **«Лучший»** (макс. остаток лимита), автопереключение при `< 10%` и опциональный перезапуск Codex Desktop. *(Если Codex Switcher уже установлен — аккаунты подхватываются автоматически и импортируются в 1 клик).*
3. **Ночной кодинг (Эстафета чата)** — оставляете ПК кодить на ночь: когда текущий ход в выбранном чате Codex Desktop заканчивается или упирается в лимит, программа переключает аккаунт на следующий свободный и пишет `"продолжай"` прямо в **тот же самый чат** (`codex exec resume`), удерживая Windows от засыпания (**Keep-Awake**).

---

## Интерфейс в стиле Codex Desktop

<div align="center">

### Аккаунты и 5-часовые окна
<img src="docs/screenshot-accounts.png" alt="Аккаунты и лимиты" width="840" />

<br />

| Ночной кодинг (Эстафета чата) | Минималистичные настройки |
| :---: | :---: |
| <img src="docs/screenshot-relay.png" alt="Ночной кодинг" width="415" /> | <img src="docs/screenshot-settings.png" alt="Настройки" width="415" /> |

</div>

---

## Основные возможности

- **Безопасный прогрев без мусора в чатах** — используется официальный `codex exec --ephemeral --ignore-user-config --ignore-rules --sandbox read-only` во временном изолированном `CODEX_HOME`. Ваша текущая сессия Codex Desktop **не затрагивается**, лишние чаты **не сохраняются**.
- **Живые лимиты и таймеры** — параллельный опрос реальных лимитов (`primary` 5ч + `secondary` 7д) через `codex app-server --stdio`, отображение остатка в `%` (как в Codex) и живой обратный отсчёт до сброса.
- **Приватность по умолчанию** — почты маскируются (`al***@gmail.com`) и раскрываются кликом по карточке; во всех логах JWT, refresh-токены и полные email автоматически вырезаются (`RedactingFilter`).
- **Синхронизация refresh-токенов** — если Codex CLI обновил OAuth-токен во время прогрева, он атомарно сохраняется обратно в локальное хранилище (`accounts_local.json`), `codex-switcher` (если есть) и `~/.codex/auth.json`.
- **Автозапуск Windows без прав администратора** — Планировщик заданий Windows с явным `UserId` (0 МБ RAM в фоне + `StartWhenAvailable` для корректной работы после выхода из сна) либо автозагрузка в системный трей (`HKCU\Run`).
- **Умная пауза и тихие часы** — пауза аккаунта с Windows-уведомлением при `401` / слетевшем входе, защита недельного лимита и ночные «Тихие часы».

---

## Быстрый старт (Portable `.exe`)

1. Откройте [**Releases**](https://github.com/ivantrutnev81-maker/codex-warmup/releases/latest) и скачайте **`CodexWarmup.exe`**.
2. Положите файл в любую удобную папку (например, `D:\Tools\CodexWarmup\`) и запустите.
3. Все файлы (`config.json`, `accounts_local.json`, `state.json`, `logs\warmup.log`) создаются **рядом с `.exe`**.
4. Ваш активный аккаунт Codex Desktop подхватится автоматически — дополнительные аккаунты добавляются кнопкой **`+ Добавить`** (или импортируются из Codex Switcher в *Расширенных настройках*).
5. Включите тумблер **«Автозапуск»** внизу слева — готово!

---

## Сборка из исходников и CLI

Требования: **Windows 10/11**, **Python 3.10+**, установленный **Codex Desktop** (`OpenAI.Codex` из Microsoft Store — `codex.exe` находится автоматически, даже после автообновлений) или `codex` CLI в `PATH`.

```powershell
# 1. Клонирование и установка зависимостей
git clone https://github.com/ivantrutnev81-maker/codex-warmup.git
cd codex-warmup
pip install -r requirements.txt

# 2. Запуск графического интерфейса
python warmup.py

# 3. CLI-команды (если нужно из терминала)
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

- Все токены хранятся **исключительно локально** на вашем компьютере и никуда не отправляются.
- Не используется браузерная автоматизация, перехват кук или обход антибот-защит — только официальный бинарник `codex.exe`.
- Релизный `CodexWarmup.exe` собирается прозрачно прямо из исходников этого репозитория через [GitHub Actions](.github/workflows/release.yml) с публикацией `SHA256SUMS.txt`.

---

## Лицензия

[MIT License](LICENSE)
