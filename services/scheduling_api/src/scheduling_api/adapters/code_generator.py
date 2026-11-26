"""CSPRNG Crockford Base32 confirmation-code generator adapter."""

from __future__ import annotations

import secrets

CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CONFIRMATION_CODE_LENGTH = 8


def generate_confirmation_code() -> str:
    """Generate a CSPRNG 8-character Crockford Base32 confirmation code (~40 bits entropy)."""
    return "".join(secrets.choice(CROCKFORD_ALPHABET) for _ in range(CONFIRMATION_CODE_LENGTH))


class CrockfordCodeGenerator:
    """Default CSPRNG Crockford Base32 confirmation-code generator."""

    def generate(self) -> str:
        """Return a fresh 8-character Crockford Base32 confirmation code."""
        return generate_confirmation_code()
