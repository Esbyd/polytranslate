"""Base exception hierarchy."""

from __future__ import annotations


class PolyTranslateError(Exception):
    """Root of all application-defined errors."""


class ConfigurationError(PolyTranslateError):
    """Raised when runtime configuration is missing or unsafe."""
