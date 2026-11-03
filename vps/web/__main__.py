"""`python -m web` serves the pages; `python -m web passwd` prints a password hash for .env.

`passwd` needs only the standard library, so it runs on the server's own python3.
"""
from __future__ import annotations

import sys


def _passwd() -> None:
    from getpass import getpass

    from web.auth import hash_password

    first = getpass("Новый пароль веба: ")
    if len(first) < 10:
        sys.exit("Нужно не меньше 10 символов.")
    if getpass("Ещё раз: ") != first:
        sys.exit("Пароли не совпали.")
    print(f"WEB_PASSWORD_HASH={hash_password(first)}")


def _serve() -> None:
    import asyncio

    import structlog

    import logging_setup
    from web.app import serve
    from web.config import WebSettings

    logging_setup.configure()
    cfg = WebSettings()
    if missing := cfg.missing():
        structlog.get_logger("web").error("web_not_configured", missing=missing)
        sys.exit(1)
    asyncio.run(serve(cfg))


if __name__ == "__main__":
    _passwd() if sys.argv[1:] == ["passwd"] else _serve()
