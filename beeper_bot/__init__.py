"""Beeper Bot (Beeper Desktop API) platform plugin for Hermes Agent."""


def register(ctx):
    # Lazy import keeps `beeper_bot.policy` importable without Hermes installed.
    from .adapter import register as _register

    return _register(ctx)


__all__ = ["register"]