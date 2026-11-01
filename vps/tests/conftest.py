import os

# Settings() is built at import time; give it test values before any import.
os.environ.update(
    TELEGRAM_BOT_TOKEN="123:test",
    API_TOKEN="secret",
    OWNER_ID="42",
    GROUP_ID="-100777",
    TOPIC_WORK="2",
    TOPIC_PERSONAL="3",
    TOPIC_RESOURCES="4",
    TOPIC_TECH="5",
    TOPIC_REMINDERS="6",
    TOPIC_TASKS_WORK="7",
    TOPIC_TASKS_PERSONAL="8",
    ANTHROPIC_API_KEY="test-key",
    GOOGLE_CALENDAR_ID="cal@test",
    GOOGLE_SA_FILE="/nonexistent/sa.json",
)
