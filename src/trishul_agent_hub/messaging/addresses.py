"""Addresses (messenger.md section 4.2): ``<project>/<name>``, a bare name, or a built-in.

One function resolves every recipient. It never lets a bare name reach into another project, and it
refuses nodes that are not conversation partners (software nodes, retired participants).
"""

import re
import sqlite3

from trishul_agent_hub.errors import DomainValidationError, RecipientNotAddressable
from trishul_agent_hub.store.db import Rx, Tx

# Nodes that are software, not participants: nothing may be sent to them.
SOFTWARE_KINDS = frozenset({"policy", "runtime", "gateway"})
# Machine-wide node identities; a participant may not take one of these names.
RESERVED_NAMES = frozenset({"owner", "controller", "policy", "runtime"})
PARTICIPANT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")


def resolve_address(db: Tx | Rx, address: str, sender_project: str | None) -> sqlite3.Row:
    """The active, addressable node an address names, or ``RecipientNotAddressable``.

    ``sender_project`` is the project id a bare name is looked up in (None: only machine-wide nodes
    and nodes created without a project). ``<project>/<name>`` works from anywhere.
    """
    row: sqlite3.Row | None
    if "/" in address:
        project_name, _, name = address.partition("/")
        row = db.fetchone(
            "SELECT n.* FROM nodes n JOIN projects p ON p.id = n.project_id WHERE p.name = ? AND n.name = ?",
            (project_name, name),
        )
    else:
        row = None
        if sender_project is not None:
            row = db.fetchone(
                "SELECT * FROM nodes WHERE project_id = ? AND name = ?", (sender_project, address)
            )
        if row is None:
            row = db.fetchone("SELECT * FROM nodes WHERE project_id IS NULL AND identity = ?", (address,))
    if row is None:
        raise RecipientNotAddressable(
            f"no participant {address!r}", {"address": address, "reason": "unknown"}
        )
    check_addressable(row, address)
    return row


def check_addressable(row: sqlite3.Row, address: str) -> None:
    """Raise ``RecipientNotAddressable`` unless the node is an active conversation partner."""
    if row["kind"] in SOFTWARE_KINDS:
        raise RecipientNotAddressable(
            f"{address!r} is a software node", {"address": address, "reason": "software_node"}
        )
    if row["status"] != "active":
        raise RecipientNotAddressable(
            f"participant {address!r} is {row['status']}", {"address": address, "reason": row["status"]}
        )


def address_of(db: Tx | Rx, row: sqlite3.Row) -> str:
    """The address of a node: ``<project>/<name>`` for a participant, else its identity."""
    if row["project_id"] is not None and row["name"] is not None:
        project = db.fetchone("SELECT name FROM projects WHERE id = ?", (row["project_id"],))
        if project is not None:
            return f"{project['name']}/{row['name']}"
    return str(row["identity"])


def node_project(db: Tx | Rx, node_id: str) -> str | None:
    """The project id of a node, or None for machine-wide nodes."""
    row = db.fetchone("SELECT project_id FROM nodes WHERE id = ?", (node_id,))
    return None if row is None else row["project_id"]


def check_participant_name(name: str) -> str:
    """Return ``name`` when it is a valid participant name, else raise a validation error."""
    if not isinstance(name, str) or not PARTICIPANT_NAME_RE.match(name):
        raise DomainValidationError(f"participant name must match {PARTICIPANT_NAME_RE.pattern}")
    if name in RESERVED_NAMES:
        raise DomainValidationError(f"{name!r} is reserved for a built-in node")
    return name
