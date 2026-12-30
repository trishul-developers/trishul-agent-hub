"""The hub's claim key: 32 secret bytes that derive delivery claim tokens (PLAN_V2 section 5.2).

The key lives only in a file in the hub data directory. It is created on first start, written
atomically with mode 0600, and read once by the ``hub`` process. It is never stored in the
database, logged, put in an event or artifact, or committed. This module is the only place
that draws entropy for it, alongside ``ids.py`` (hard rule 8).
"""

import contextlib
import os
import secrets
from pathlib import Path

from trishul_agent_hub.errors import ClaimKeyError
from trishul_agent_hub.platform import restrict_to_owner

CLAIM_KEY_FILENAME = "claim.key"
CLAIM_KEY_BYTES = 32


def load_or_create_claim_key(data_dir: Path) -> bytes:
    """Return the claim key in ``data_dir``, creating the file when it does not exist.

    Raises ``ClaimKeyError`` when an existing file does not hold exactly 32 bytes: a damaged key
    is never silently replaced.
    """
    path = data_dir / CLAIM_KEY_FILENAME
    try:
        return _read(path)
    except FileNotFoundError:
        pass
    temporary = data_dir / f".{CLAIM_KEY_FILENAME}.{secrets.token_hex(8)}.tmp"
    key = secrets.token_bytes(CLAIM_KEY_BYTES)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            restrict_to_owner(temporary)
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
        # A hard link fails if the final name already exists, so a concurrent writer is never clobbered.
        try:
            os.link(temporary, path)
        except FileExistsError:
            return _read(path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
    return key


def _read(path: Path) -> bytes:
    key = path.read_bytes()
    if len(key) != CLAIM_KEY_BYTES:
        raise ClaimKeyError(
            f"claim key file {path} holds {len(key)} bytes, expected {CLAIM_KEY_BYTES}; "
            "repair or remove it (outstanding claims become visible again after their timeout)"
        )
    return key
