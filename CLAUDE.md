# vault-bridge

Telegram-группа с темами ↔ волт Obsidian, вики и теги на Codex CLI, голос через TinyASR INT4, напоминания в Google Calendar, трекер задач.
Подробности: `README.md`, `docs/README.md`, `docs/architecture.md`, `docs/migration-plan.md`, `docs/testing.md`.

Выделен из `Sn0w4all/fde-course` (`project_3/`) 2026-11-01. Каталог всех проектов: `Sn0w4all/projects-hub`.

## Где что работает

| Часть | Код | Где запущено |
|---|---|---|
| Бот, API, STT, vault-sync | `vps/` | KG VPS `root@185.224.208.129`, `/opt/vault-bridge`, compose-проект `vault-bridge` |
| Синк, вики, guard | `mac/` | Этот Mac, launchd `com.vault-bridge.sync` и `com.vault-bridge.guard` |

launchd запускает код прямо из `~/dev/vault-bridge/mac`. Папку нельзя двигать без правки `~/Library/LaunchAgents/com.vault-bridge.*.plist`.

Стек Vault Bridge на KZ остановлен. Возврат на старый KZ требует ручного переноса актуальных данных по [инструкции KG](https://github.com/Sn0w4all/vps-infra/blob/main/docs/vps-kg.md).

## Деплой на KG

Запускать из корня репозитория:

```bash
rsync -a --exclude .env --exclude '.env.*' --exclude .venv --exclude data --exclude secrets vps/ root@185.224.208.129:/opt/vault-bridge/
ssh root@185.224.208.129 'cd /opt/vault-bridge && bash ops/deploy.sh'
```

Откат: `ops/rollback.sh` на сервере. Образы `stt` и `vault-sync` он не откатывает. Для STT см. [отдельный порядок](docs/architecture.md#сборка-и-откат-stt).

## Переключатели

| Что | Где | Значение |
|---|---|---|
| Бот пишет в волт | `VAULT_DIR=/vault` в `.env` сервера | включено |
| Бот отправляет заметки | `PUBLISH_NOTES=true` в `.env` сервера | включено; отправки с Mac нет с 03.11.2026, без флага заметки не уходят совсем |
| Теги | файл `TWH/Теги.md` в волте | включено, нет файла — нет шага |
| Файлы задач `TWH/Tasks` | `TASK_FILES=true` в `.env` сервера | включено |
| Журнал дел для вики | `TASK_JOURNAL=true` в `.env` сервера | включено 04.11.2026, догнал дни с 31.10 |
| Веб задач, порт 9444 | `WEB_PASSWORD_HASH` в `.env` сервера, ставит `ops/web-setup.sh` | включено 03.11.2026, версия 2.0.1 с 05.11.2026 |

## Правки Mac

Правка в `mac/` начинает работать со следующего запуска launchd, деплой не нужен.
Проверяйте фоновые задачи через launchd. Для Codex передаётся явный `codex_https_proxy` при его наличии, поскольку окружение Terminal и launchd различается. Код читает `llm_provider` из `mac/config.toml`; значение `claude` оставляет прежний путь для возврата. Обработку от имени Codex проверяйте на отдельной копии волта и состояния. Серверный Anthropic API остаётся частью контура задач и напоминаний.

## Тесты

```bash
cd vps && uv run --extra dev pytest -q
cd mac && uv run --extra dev pytest -q
```

GitHub Actions гоняет оба набора на каждый push: `.github/workflows/tests.yml`.

Всегда: документация, схемы и тесты входят в изменение. Новый этап получает сквозные сценарии в `vps/tests/test_e2e.py`, старые кейсы пересматриваются. Подробности и чек-лист: `docs/testing.md`.

## Схемы

`docs/*.html` собраны из текста внутри самой страницы (`<textarea id="am-source">`). Чтобы обновить схему: достать этот текст, поправить и пересобрать командой `am render <файл> -o docs/<имя>.html --no-open` из скилла `answer-me-with-html`. В именах узлов `flow` нельзя писать запятые. Новый или изменённый сценарий обновляется и в `docs/architecture-c4.html`.

## Секреты

В Git не лежат. После свежего клона взять из бэкапа или с сервера:

- `vps/.env`: копия на сервере, вручную, rsync её не трогает.
- `mac/config.toml`: `chmod 600`.
- `/opt/vault-bridge/secrets/google-sa.json`: только на сервере.

## Ограничения

- KG: 1 vCPU, 961 MB RAM, общий сервер с VPN и другими сервисами. Новые сервисы проверять через `docker stats`.
- Состояние на Mac: `~/.vault-bridge/`, оно не зависит от расположения репозитория.

## Версии

Номер версии хранится в `vps/web/views.py` (`VERSION`) и в теге git `vX.Y`. Новая версия: поднять `VERSION`, дописать раздел в `CHANGELOG.md`, поставить тег после выкатки.
