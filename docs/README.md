# Документация Vault Bridge

Рабочий VPS — **KG**. **KZ** — прежний сервер, сохранённый для ручного отката. [Инструкция KG](https://github.com/Sn0w4all/vps-infra/blob/main/docs/vps-kg.md). Действующий стек Vault Bridge работает на KG, Codex CLI для вики и тегов — на Mac.

| Документ | Что внутри |
|---|---|
| [../README.md](../README.md) | установка и настройка |
| [architecture.md](architecture.md) | компоненты, потоки, данные, надёжность, безопасность, эксплуатация |
| [architecture-c4.html](architecture-c4.html) | схемы C4 и sequence-диаграмма на каждый сценарий: начинать лучше с неё |
| [architecture.html](architecture.html) | подробная схема текущего состояния, данные и сбои |
| [architecture-proposed.html](architecture-proposed.html) | целевая схема и что меняется |
| [wiki-build.html](wiki-build.html) | как Codex собирает вики на Mac, контроль diff и защита источников |
| [migration-plan.md](migration-plan.md) | план и статус переноса синхронизации на VPS |
| [tags-seed.md](tags-seed.md) | начальный словарь тегов для `TWH/Теги.md` |
| [testing.md](testing.md) | слои тестов, сквозные сценарии, чек-лист после выкатки |
