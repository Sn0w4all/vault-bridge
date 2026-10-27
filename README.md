# Vault Bridge — Telegram ↔ Obsidian

Приватная TG-группа с 4 темами, синхронизированная с волтом Obsidian.

| Тема TG | Что туда пишешь | Куда попадает в волте | Что приходит из волта |
|---|---|---|---|
| Работа | записки, драфты, поручения | `Inbox/Work/` → `Wiki/Work/` | заметки и канвасы из `Work/` |
| Личное | мысли, напоминания, конспекты | `Inbox/Personal/` → `Wiki/Personal/` | из `Personal/` |
| Ссылки и файлы | ссылки, документы, фото | `Inbox/Resources/` (+`_files/`) → `Wiki/Resources/` | из `Resources/` |
| Тех | — (пишут боты и сервисы) | не попадает | отчёт о синке, алерты |

```
TG-группа ──long-poll──► VPS bridge (Docker, KZ) — круглосуточная очередь
                              ▲ ssh -L (порт наружу не открыт)
Mac, раз в сутки:  PULL → PUSH → COMPILE (claude -p) → отчёт в «Тех»
                              ↓
                       Obsidian Sync → телефон
```

Доплачивать ничего не нужно: используются KZ VPS, Obsidian Sync и подписка Claude Code.

## Реакции-квитанции
- ✍ — сообщение сохранено на сервере (не потеряется, даже если Mac выключен неделю).
- 👌 — сообщение уже лежит в волте.

## Команды бота
- `/ids` — показать `chat_id` и `message_thread_id` (для настройки).
- `/status` — сколько сообщений ждёт синка.
- `/del` ответом на сообщение — удалить его из TG и пометить удалённым в волте
  (Telegram не сообщает ботам об удалениях, поэтому удаляй так).

---

## Установка

### 1. Бот
1. [@BotFather](https://t.me/BotFather) → `/newbot` → сохрани токен.
2. `/setprivacy` → выбери бота → **Disable** (бот должен видеть все сообщения в группе).

### 2. Группа
1. Создай группу (только ты) → Настройки → включи **Темы**.
2. Создай темы: *Работа*, *Личное*, *Ссылки и файлы*, *Тех*.
3. Добавь бота и сделай админом с правом **удалять сообщения** (нужно для `/del`).

### 3. VPS (KZ)
```bash
rsync -av --exclude .env --exclude .venv --exclude data project_3/vps/ root@5.39.253.253:/opt/vault-bridge/
ssh root@5.39.253.253
cd /opt/vault-bridge && cp env.example .env && nano .env   # TELEGRAM_BOT_TOKEN, OWNER_ID, API_TOKEN
bash ops/deploy.sh
```
- `OWNER_ID`: напиши боту в личку `/ids`, `chat_id` там и есть твой id.
- `API_TOKEN`: любой длинный секрет, например `openssl rand -hex 32`.
- Затем отправь `/ids` в каждой теме группы, впиши `GROUP_ID` и `TOPIC_*` в `.env` и снова запусти `bash ops/deploy.sh`.

### 4. Mac
```bash
cd project_3/mac
cp config.toml.example config.toml      # путь к волту, API_TOKEN, папки разделов
uv run python sync.py --baseline        # отметить существующие заметки как уже отправленные
uv run python sync.py --once            # первый полный прогон
```
Без `--baseline` весь текущий волт уйдёт в TG. Флаг `--baseline` запускается один раз.

Нужно, чтобы `ssh root@5.39.253.253` проходил по ключу без пароля, а Claude Code был залогинен (`claude` в терминале).

Если вход через браузер истекает и сборка вики падает с `OAuth session expired`, получите долгоживущий токен командой `claude setup-token` и впишите его в `mac/config.toml`: `claude_oauth_token = "..."`. Синк передаст его `claude` через `CLAUDE_CODE_OAUTH_TOKEN`. Файл должен быть закрыт (`chmod 600`, он в `.gitignore`).

### 5. Расписание (launchd)
```bash
sed "s|__DIR__|$PWD|g" launchd/com.vault-bridge.sync.plist > ~/Library/LaunchAgents/com.vault-bridge.sync.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.vault-bridge.sync.plist
```
launchd запускает синк каждый час и при входе в систему, а `--if-due` пропускает запуск, если сегодня уже был успешный прогон после `run_after_hour` (07:00). Получается «раз в сутки, как только Mac проснулся», и пропущенные дни догоняются сами.

Если волт лежит в `~/Documents`, `~/Desktop` или iCloud Drive, macOS может заблокировать фоновый доступ. Тогда выдай `uv` право «Полный доступ к диску» (Системные настройки → Конфиденциальность).

Логи: `~/.vault-bridge/sync.log`. Снапшоты вики: `~/.vault-bridge/backups/`.

### 6. Уведомления в «Тех» от своих сервисов
На KZ VPS:
```bash
/opt/vault-bridge/ops/notify.sh "⚠️ disk 90%"
```
С другого сервера:
```bash
curl -s "https://api.telegram.org/bot$TOKEN/sendMessage" -d chat_id=$GROUP_ID -d message_thread_id=$TOPIC_TECH --data-urlencode text="BY VPS: 3x-ui restarted"
```

---

## Как это работает

**PULL.** Каждое сообщение (альбом целиком) становится файлом `Inbox/<Block>/YYYY-MM-DD_<msg_id>.md` с frontmatter `source: tg, compiled: false`. Запись атомарная, подтверждение (ack) уходит на сервер только после записи на диск. Правка сообщения в TG перезаписывает тот же файл.

**PUSH.** Новые и изменённые `.md`/`.canvas` в `Work/`, `Personal/`, `Resources/` уходят в свою тему полным текстом (Markdown → HTML Telegram, длинное режется на части). Изменённая заметка **редактирует** старое сообщение. Канвас отправляется текстовым конспектом: группы, карточки, связи «A → B». Заметки из TG (`source: tg`), `Inbox/` и `Wiki/` обратно не уходят.

**COMPILE.** Для каждого раздела с новыми записками вызывается `claude -p` (только Read/Write/Edit/Glob/Grep, внутри волта). Записки встраиваются в тематические страницы `Wiki/<Block>/`, обновляется `index.md`, у записок выставляется `compiled: true`. Сырые файлы не удаляются никогда, поэтому вики можно пересобрать.

**Консистентность.**
- Сообщение удаляется из очереди только после подтверждения записи в волт, а правка во время синка оставляет его в очереди.
- Синк пишет только в `Inbox/` и `Wiki/`, поэтому конфликтов с Obsidian Sync нет.
- Каждый шаг идемпотентен, упавший прогон просто повторится через час.
- Предохранитель: если изменилось больше `max_push_per_run` заметок, PUSH останавливается и пишет в «Тех» (`sync.py --once --force-push`, чтобы отправить всё).

**Ограничения.**
- Файлы больше 20 МБ остаются в TG, в волт попадает ссылка (лимит Bot API).
- Переименованная заметка уходит как новый пост.
- Удалённая в волте заметка остаётся в TG.

## Разработка
```bash
cd vps && uv run --extra dev pytest -q
cd mac && uv run --extra dev pytest -q
```
