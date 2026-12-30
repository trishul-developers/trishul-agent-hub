"""REST router for events read operations (H1.09, scoped by H2.03)."""

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, Query

from trishul_agent_hub.api.dependencies import current_actor, get_store
from trishul_agent_hub.domain.events import read_events_for
from trishul_agent_hub.store.db import Store

router = APIRouter(prefix="/events", tags=["events"])


@router.get("")
def list_events(
    cursor: int = Query(0, ge=0),
    entity: str | None = None,
    entity_id: str | None = None,
    limit: int = Query(200, ge=1, le=1000),
    actor: str = Depends(current_actor),
    store: Store = Depends(get_store),
) -> dict[str, Any]:
    with store.read() as rx:
        page = read_events_for(rx, actor, cursor_seq=cursor, entity=entity, entity_id=entity_id, limit=limit)
    return {
        "events": [asdict(event) for event in page.events],
        "next_cursor": page.next_cursor,
    }
