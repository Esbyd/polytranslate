"""Base exception hierarchy."""

from __future__ import annotations


class PolyTranslateError(Exception):
    """Root of all application-defined errors."""


class ConfigurationError(PolyTranslateError):
    """Raised when runtime configuration is missing or unsafe."""


class KeyRingError(ConfigurationError):
    """Key ring missing, malformed, or lacking a version. Messages never contain key material."""


class NotFoundError(PolyTranslateError):
    """The row does not exist *or belongs to another user* (deliberately indistinguishable)."""


class DecryptionError(PolyTranslateError):
    """Ciphertext is malformed, tampered with, bound to another context, or uses an unknown key."""
