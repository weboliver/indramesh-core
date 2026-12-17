"""Field-level Fernet encryption for database columns and stored secrets.

Values are encrypted with the process-wide ``MultiFernet`` built from
``FERNET_KEY`` (plus an optional ``FERNET_KEY_OLD`` during a key rotation) and
carry a ``v1:`` version prefix. Ciphertext that cannot be decrypted raises
``SecretDecryptionError`` — a wrong key fails loudly instead of becoming a
usable placeholder credential.
"""

from typing import Any
from sqlalchemy import String
from sqlalchemy import TypeDecorator
from sqlalchemy.engine.interfaces import Dialect
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
import os

# Always a MultiFernet — with one key unless a rotation is in progress, so
# encrypt/decrypt behave exactly as a bare Fernet does for existing installs.
_fernet: MultiFernet | None = None

VERSION_PREFIX = b"v1:"

SECRET_DECRYPTION_MESSAGE = (
    "A stored secret could not be decrypted with the configured Fernet key(s). "
    "Run `python -m app.maintenance rotate-fernet-key --check` to list the "
    "affected values."
)


class SecretDecryptionError(RuntimeError):
    """A stored ciphertext could not be decrypted with the configured keys.

    The message deliberately never contains the stored value or a key. The
    optional ``table``/``column`` identify where the bad ciphertext was read,
    so the server can log one bounded location line.
    """

    def __init__(
        self, *, table: str | None = None, column: str | None = None
    ) -> None:
        self.table = table
        self.column = column
        super().__init__(SECRET_DECRYPTION_MESSAGE)


def init_fernet() -> MultiFernet:
    """Initialize the global MultiFernet instance from the FERNET_KEY env vars.

    Called from lifespan startup. Raises RuntimeError if FERNET_KEY is missing
    or invalid (not a valid 32-byte urlsafe-base64-encoded key).

    ``FERNET_KEY_OLD`` is optional and exists only for a key rotation: when set,
    it is appended as the second key, so ciphertext written under the old key
    stays readable while every new write uses ``FERNET_KEY``. Unset or empty
    leaves a single-key MultiFernet, which is the normal state. An invalid
    ``FERNET_KEY_OLD`` raises instead of being dropped — a silently ignored old
    key would make every value it protects fail to decrypt.
    """
    global _fernet
    key = os.environ.get("FERNET_KEY")
    if not key:
        raise RuntimeError(
            "FERNET_KEY environment variable is required but not set. "
            "Generate one with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
    try:
        keys = [Fernet(key.encode() if isinstance(key, str) else key)]
    except Exception as e:
        raise RuntimeError(
            f"FERNET_KEY is invalid: {e}. "
            "Generate a valid key with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
    old_key = os.environ.get("FERNET_KEY_OLD")
    if old_key:
        try:
            keys.append(Fernet(old_key.encode() if isinstance(old_key, str) else old_key))
        except Exception as e:
            raise RuntimeError(
                f"FERNET_KEY_OLD is invalid: {e}. It is only set during a key rotation — "
                "either supply the previous key in the same format as FERNET_KEY or unset it."
            )
    _fernet = MultiFernet(keys)
    return _fernet


def get_fernet() -> MultiFernet:
    """Return the global MultiFernet instance. Raises RuntimeError if not initialized."""
    if _fernet is None:
        raise RuntimeError("Fernet not initialized — call init_fernet() during startup")
    return _fernet


class EncryptedString(TypeDecorator):
    """SQLAlchemy TypeDecorator for Fernet-encrypted string columns.

    Encrypts values on write (process_bind_param), decrypts on read
    (process_result_value). Prepends the "v1:" version prefix; the global
    MultiFernet carries the previous key while a rotation is in progress, so
    old ciphertext keeps decrypting while new writes use the current key.

    An undecryptable value raises ``SecretDecryptionError`` (the column name is
    captured for the server log) instead of returning a placeholder string.

    Usage:
        source_bearer_token: Mapped[str] = mapped_column(EncryptedString(800))
    """

    impl = String
    cache_ok = True

    def __init__(self, length: int = 800, **kwargs: Any) -> None:
        super().__init__(length=length, **kwargs)
        self._column: Any = None

    def _set_parent(self, parent: Any, outer: bool = False, **kw: Any) -> None:
        """Remember the bound column so decryption failures can name it."""
        self._column = parent
        super()._set_parent(parent, outer=outer, **kw)

    @property
    def impl_cache_key(self) -> Any:
        """Include length in cache key to prevent collisions."""
        return self.impl.length

    def process_bind_param(
        self, value: str | None, dialect: Dialect
    ) -> str | None:
        """Encrypt plaintext value before writing to database."""
        if value is None:
            return None
        fernet = get_fernet()
        ciphertext: bytes = fernet.encrypt(value.encode("utf-8"))
        stored: bytes = VERSION_PREFIX + ciphertext
        return stored.decode("utf-8")

    def process_result_value(
        self, value: str | None, dialect: Dialect
    ) -> str | None:
        """Decrypt ciphertext value after reading from database."""
        if value is None:
            return None
        stored = value.encode("utf-8")
        if not stored.startswith(VERSION_PREFIX):
            # Handle legacy unencrypted data (migration in progress)
            return value
        ciphertext = stored[len(VERSION_PREFIX):]
        fernet = get_fernet()
        try:
            return fernet.decrypt(ciphertext).decode("utf-8")
        except InvalidToken:
            column = getattr(self._column, "name", None)
            table = getattr(getattr(self._column, "table", None), "name", None)
            raise SecretDecryptionError(table=table, column=column) from None
