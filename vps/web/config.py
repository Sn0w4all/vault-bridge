"""The web service's settings. Compose passes it these few, never the bot's whole .env."""
from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class WebSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="WEB_", extra="ignore")

    password_hash: str = ""
    secret: str = ""
    # The bot's WEB_API_TOKEN: it opens the task routes of the bot's API and nothing else.
    api_token: str = ""
    bot_url: str = "http://bridge:8088"
    host: str = "0.0.0.0"
    port: int = 9444
    # fullchain.pem and privkey.pem; a renewed certificate is picked up without a restart.
    cert_dir: str = "/certs"
    session_days: int = 30
    # A due date typed as «дд.мм» gets its year from today's date here.
    tz: str = "Europe/Moscow"

    def missing(self) -> list[str]:
        names = {"WEB_PASSWORD_HASH": self.password_hash, "WEB_API_TOKEN": self.api_token}
        missing = [k for k, v in names.items() if not v]
        if len(self.secret) < 32:
            missing.append("WEB_SECRET (32+ characters)")
        return missing
