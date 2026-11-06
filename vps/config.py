"""Application configuration loaded from environment / .env via pydantic-settings."""
from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict

# Blocks whose messages are mirrored into the vault, and their folder under TWH and
# TWH/Inbox. "tech" is TG-only.
VAULT_FOLDERS = {"work": "Work", "personal": "Pers", "resources": "Files"}
VAULT_BLOCKS = tuple(VAULT_FOLDERS)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- secrets / required ---
    telegram_bot_token: str
    api_token: str

    # --- access control ---
    owner_id: int
    # 0 until known: the bot still answers /ids so you can look the values up.
    group_id: int = 0

    # --- forum topics (message_thread_id) ---
    topic_work: int = 0
    topic_personal: int = 0
    topic_resources: int = 0
    topic_tech: int = 0
    # Reminders → Google Calendar. Not a vault block: never mirrored to the Mac.
    topic_reminders: int = 0
    # Task lists. Not vault blocks either: tasks live in the `tasks` table.
    topic_tasks_work: int = 0
    topic_tasks_personal: int = 0
    # Morning digest of each list, local time. The work list skips weekends.
    digest_hour: int = 8

    # --- voice transcription ---
    # URL of the stt container (http://stt:8099); empty turns transcription off.
    stt_url: str = ""
    stt_timeout_sec: int = 240
    stt_scan_interval_sec: int = 60
    # Also post the text as a reply under the voice message.
    show_transcript: bool = True

    # --- reminders → Google Calendar ---
    # Haiku turns "в пятницу в половине одиннадцатого…" into date/time/title.
    anthropic_api_key: str = ""
    llm_model: str = "claude-haiku-5-5"
    tz: str = "Europe/Moscow"
    google_calendar_id: str = ""
    # Service-account JSON, mounted read-only by docker-compose.
    google_sa_file: str = ""
    default_duration_min: int = 30
    popup_minutes: int = 10

    @property
    def reminders_ready(self) -> bool:
        return bool(
            self.topic_reminders and self.anthropic_api_key
            and self.google_calendar_id and self.google_sa_file
        )

    # --- vault (docs/migration-plan.md, stage 2) ---
    # Folder kept in sync by `ob`. Set = the bot writes notes itself and the Mac's
    # /pending goes empty. Empty = the Mac pulls, as before.
    vault_dir: str = ""
    vault_inbox: str = "TWH/Inbox"
    # Obsidian Sync Standard refuses bigger files: they would stay on this server.
    vault_max_file_mb: int = 5
    vault_scan_interval_sec: int = 5
    # Own notes under these folders go to their topics once a day (stage 3 of the migration).
    # Off until the record of what Telegram already has was moved here from the Mac.
    publish_notes: bool = False
    publish_hour: int = 7
    max_publish_per_run: int = 30
    vault_notes: str = "TWH"
    # The task lists as Obsidian Tasks files (tracker step Б). The `tasks` table stays the
    # truth: the bot rewrites the files and reads the owner's edits back.
    task_files: bool = False
    vault_tasks: str = "TWH/Tasks"
    # Once a day the bot writes what happened to tasks and reminders into Inbox, so the wiki
    # learns from the tracker and the calendar too (bridge/journal.py).
    task_journal: bool = False
    # `ob` runs as the image's `node` user; -1 leaves ownership alone.
    vault_uid: int = 1000
    # File that vault-sync rewrites each time `ob` is fully synced (vault-sync/run.mjs).
    # Set = the watch reports a client that has not synced for a while. Empty = not checked.
    vault_sync_state: str = ""

    # --- watch ---
    watch_interval_sec: int = 600
    # A dead-man's switch such as healthchecks.io: pinged only while all checks pass, so it
    # also tells when the whole server is gone. Empty = no ping.
    heartbeat_url: str = ""

    # --- limits ---
    # Bot API getFile refuses anything above 20 MB.
    max_file_mb: int = 20
    file_retry_interval_sec: int = 300
    # Attachments stay this long after delivery; 0 keeps them forever.
    files_keep_days: int = 7
    files_cleanup_interval_sec: int = 21600

    # --- api ---
    api_host: str = "0.0.0.0"  # inside the container; compose publishes on 127.0.0.1 only
    api_port: int = 8088
    # The web service's key: it opens only the task routes. Empty = the web is off.
    web_api_token: str = ""

    # --- storage ---
    db_path: str = "data/bridge.db"
    files_dir: str = "data/files"

    @property
    def topics(self) -> dict[str, int]:
        return {
            "work": self.topic_work,
            "personal": self.topic_personal,
            "resources": self.topic_resources,
            "tech": self.topic_tech,
        }

    def block_for_thread(self, thread_id: int | None) -> str | None:
        for block, tid in self.topics.items():
            if tid and tid == thread_id:
                return block
        return None

    @property
    def task_topics(self) -> dict[str, int]:
        return {"work": self.topic_tasks_work, "personal": self.topic_tasks_personal}

    def area_for_thread(self, thread_id: int | None) -> str | None:
        for area, tid in self.task_topics.items():
            if tid and tid == thread_id:
                return area
        return None

    @property
    def max_file_bytes(self) -> int:
        return self.max_file_mb * 1024 * 1024


settings = Settings()  # type: ignore[call-arg]
