"""Web view of the task lists (tracker step В): a separate process with no storage.

It reads and changes tasks only through the bot's API, so the bot stays the one writer of
the table, the cards and the Obsidian files.
"""
