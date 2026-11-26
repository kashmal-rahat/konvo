"""Confirmation-code generator port."""

from __future__ import annotations

from typing import Protocol


class CodeGenerator(Protocol):
    """Generates candidate 8-character Crockford Base32 confirmation codes."""

    def generate(self) -> str:
        """Return a fresh confirmation code candidate."""
        ...
