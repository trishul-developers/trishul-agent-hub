"""MCP tools (PLAN 3.1): thin wrappers that parse, call the existing service and return JSON.

Every tool acts as the node whose bearer token authenticated the request; none accepts an
identity argument (hard rule 7). A node or run token already names its node. An app credential
names its participant through the ``session`` argument, which the session service resolves to the
open binding it belongs to (messenger.md section 6.2). Permissions are enforced by the services on
each call.
"""

import base64
import binascii
import contextlib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from mcp_types import CallToolResult

from trishul_agent_hub.auth.nodes import NodeService
from trishul_agent_hub.auth.permissions import Actor, Context, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.config.schemas import ProjectConfig
from trishul_agent_hub.domain.agents import AgentService
from trishul_agent_hub.domain.artifacts import ArtifactService
from trishul_agent_hub.domain.catalog import CatalogProvider, CatalogService
from trishul_agent_hub.domain.events import read_events_for
from trishul_agent_hub.domain.participants import ParticipantService
from trishul_agent_hub.domain.projects import ProjectService
from trishul_agent_hub.domain.protocol import AGENT_PROTOCOL
from trishul_agent_hub.domain.providers import ProviderService
from trishul_agent_hub.domain.reviews import ReviewService
from trishul_agent_hub.domain.roles import RoleService
from trishul_agent_hub.domain.routing import RoutingService
from trishul_agent_hub.domain.sessions_join import NOT_JOINED_TEXT, SessionService
from trishul_agent_hub.domain.task_states import TERMINAL
from trishul_agent_hub.domain.tasks import TaskFields, TaskFilter, TaskService
from trishul_agent_hub.errors import (
    AttemptLimitReached,
    DomainError,
    DomainValidationError,
    NotFound,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.mcp.auth import current_actor
from trishul_agent_hub.mcp.errors import error_result, ok_result
from trishul_agent_hub.messaging.deliveries import DeliveryService
from trishul_agent_hub.messaging.escalations import EscalationService
from trishul_agent_hub.messaging.inbox_wait import InboxSignal, visible_count
from trishul_agent_hub.messaging.messages import MessageService
from trishul_agent_hub.settings import HubSettings
from trishul_agent_hub.store.db import Store

MAX_INLINE_CONTENT_BYTES = 256 * 1024
_EVENTS_PAGE = 200
# The default wait for inbox_wait (owner decision 2026-11-04); a lower cap in settings lowers it too.
_DEFAULT_WAIT_SECONDS = 900


def _wait_guidance(svc: Services, provider: str | None) -> dict[str, Any]:
    """The configured safe wait of the caller's provider and of every provider that has one."""
    table = {
        name: p.safe_wait_seconds
        for name, p in svc.config.providers.providers.items()
        if p.safe_wait_seconds is not None
    }
    return {
        "safe_wait_seconds": table.get(provider) if provider is not None else None,
        "safe_wait_seconds_by_provider": table,
    }


@dataclass(frozen=True)
class Services:
    """The existing domain services the tools call."""

    store: Store
    clock: Clock
    config: ProjectConfig
    tasks: TaskService
    nodes: NodeService
    messages: MessageService
    deliveries: DeliveryService
    escalations: EscalationService
    artifacts: ArtifactService
    reviews: ReviewService
    catalog: CatalogService
    agents: AgentService
    providers: ProviderService
    routing: RoutingService
    projects: ProjectService
    roles: RoleService
    participants: ParticipantService
    sessions: SessionService
    inbox: InboxSignal
    inbox_wait_max_seconds: int

    @classmethod
    def build(
        cls,
        store: Store,
        clock: Clock,
        ids: IdFactory,
        settings: HubSettings,
        provider: CatalogProvider,
        claim_key: bytes,
        inbox: InboxSignal,
    ) -> Services:
        """Wire the services exactly as the REST dependencies do, from the live catalog (AV.6)."""
        config = provider.current().config
        roles = {name: tuple(role.task_kinds) for name, role in config.roles.roles.items()}
        tasks = TaskService(store, clock, ids, roles=roles)
        return cls(
            store=store,
            clock=clock,
            config=config,
            agents=AgentService(store, clock, ids, provider),
            providers=ProviderService(store, clock, ids, provider),
            routing=RoutingService(store, clock, ids, provider, tasks),
            projects=ProjectService(store, clock, ids),
            roles=RoleService(store, clock, ids),
            participants=ParticipantService(store, clock, ids, inbox=inbox),
            sessions=SessionService(store, clock, ids, claim_key, inbox=inbox),
            inbox=inbox,
            inbox_wait_max_seconds=settings.inbox_wait_max_seconds,
            tasks=tasks,
            catalog=CatalogService(store, clock, ids, provider),
            nodes=NodeService(store, clock, ids, config),
            messages=MessageService(store, clock, ids, exchange_limit=settings.exchange_limit),
            deliveries=DeliveryService(
                store, clock, ids, max_delivery_attempts=settings.max_delivery_attempts, claim_key=claim_key
            ),
            escalations=EscalationService(store, clock, ids),
            artifacts=ArtifactService(
                store=store,
                data_dir=settings.data_dir,
                clock=clock,
                ids=ids,
                max_artifact_bytes=settings.max_artifact_bytes,
            ),
            reviews=ReviewService(
                store,
                clock,
                ids,
                tasks,
                cross_provider_tiers=config.routing.review_rules.cross_provider_required,
            ),
        )


def _pending_while_bound(svc: Services, acting: str) -> int:
    """The visible count for a waiting chat, read after checking its session binding in the same
    snapshot. A session that ends during the wait therefore stops the wait with ``session_ended``.
    """
    with svc.store.read() as rx:
        load_actor(rx, acting)
        return visible_count(rx, format_ts(svc.clock.now()), acting)


class HubTools:
    """The tool set; one method per tool, registered by name on the MCP server.

    The services are built per call from the live catalog, so a tool call after an apply sees
    the new version without a restart (AV.6).
    """

    def __init__(self, build: Callable[[], Services]) -> None:
        self._build = build

    @property
    def _svc(self) -> Services:
        return self._build()

    def _run(
        self, fn: Callable[[Actor], Any], session: str | None = None, *, required: bool = True
    ) -> CallToolResult:
        """Run ``fn`` as the acting participant; domain errors become tool errors (REST body).

        ``required`` is False for the tools an app credential may use before it joins; with a
        ``session`` they still act as its participant.
        """
        try:
            actor = current_actor()
            if session is not None or required:
                actor = self._svc.sessions.actor_for_call(actor, session)
            return ok_result(fn(actor))
        except DomainError as exc:
            return error_result(exc)

    # ------------------------------------------------------------------ catalog

    def catalog_get(self, file: str | None = None, session: str | None = None) -> CallToolResult:
        """The live catalog, or one file of it, with its version and sha256."""
        return self._run(lambda actor: self._svc.catalog.get(actor.ref, file), session)

    def catalog_validate(self, files: dict[str, str | None], session: str | None = None) -> CallToolResult:
        """Validate a replacement of some catalog files; returns located errors. Writes nothing."""
        return self._run(lambda actor: self._svc.catalog.validate(actor.ref, files), session)

    def catalog_apply(
        self,
        files: dict[str, str | None],
        expected_sha256: str,
        note: str,
        idempotency_key: str,
        session: str | None = None,
    ) -> CallToolResult:
        """Apply a replacement of some catalog files against the live sha256."""
        return self._run(
            lambda actor: self._svc.catalog.apply(
                actor.ref, files, expected_sha256, note, idempotency_key=idempotency_key
            ),
            session,
        )

    # ------------------------------------------------------------------ identity and joining

    def whoami(self, session: str | None = None) -> CallToolResult:
        """Your identity, role, address, pending count, open tasks and the agent protocol. An app
        session that has not joined gets the instructions for joining instead.
        """

        def fn(actor: Actor) -> Any:
            if actor.app_credential_id is not None and actor.binding_id is None:
                return {
                    "identity": actor.identity,
                    "kind": actor.kind,
                    "joined": False,
                    "how_to_join": NOT_JOINED_TEXT,
                    "protocol": AGENT_PROTOCOL,
                    **_wait_guidance(self._svc, actor.provider),
                }
            svc = self._svc
            tasks = svc.tasks.list_tasks_for(actor.ref)
            open_tasks = [
                {"id": t.id, "title": t.title, "status": str(t.status), "version": t.version}
                for t in tasks
                if t.status not in TERMINAL and (t.owner_node == actor.ref or actor.ref in t.participants)
            ]
            role = svc.config.roles.roles.get(actor.role) if actor.role else None
            view: dict[str, Any] = {
                **asdict(actor),
                "joined": actor.binding_id is not None or actor.app_credential_id is None,
                "open_tasks": open_tasks,
                "project": svc.config.project.name,
                "protocol": AGENT_PROTOCOL,
                **_wait_guidance(svc, actor.provider),
                "role_card": svc.config.cards.get(role.card) if role is not None else None,
            }
            if actor.binding_id is not None:
                view.update(svc.sessions.whoami_view(actor))
            elif actor.app_credential_id is None:
                view.update(svc.sessions.node_whoami_view(actor))
            return view

        return self._run(fn, session, required=False)

    def session_join(
        self,
        role: str,
        idempotency_key: str,
        project_dir: str | None = None,
        project: str | None = None,
        name: str | None = None,
        replace: bool = False,
    ) -> CallToolResult:
        """Join a role of a project as this chat. Give project_dir (the project's folder, registered
        with project_register first) or project. The result has your `session` handle: pass it on
        every later call. `name` picks a participant; without it a new `<role>-<n>` is made.
        `replace=true` takes over a participant another chat holds.
        """
        return self._run(
            lambda actor: {
                **self._svc.sessions.join(
                    actor,
                    role=role,
                    idempotency_key=idempotency_key,
                    project=project,
                    project_dir=project_dir,
                    name=name,
                    replace=replace,
                ),
                **_wait_guidance(self._svc, actor.provider),
            },
            required=False,
        )

    def session_leave(self, session: str, idempotency_key: str) -> CallToolResult:
        """End this chat's session. Its participant stays; another chat may join it later."""
        return self._run(
            lambda actor: self._svc.sessions.leave(actor, idempotency_key=idempotency_key), session
        )

    # ------------------------------------------------------------------ tasks

    def task_list(
        self,
        status: str | None = None,
        owner: str | None = None,
        kind: str | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """List the tasks you may read. `owner` is a node identity; filters are optional."""

        def fn(actor: Actor) -> Any:
            owner_node = self._svc.nodes.resolve(owner).id if owner is not None else None
            task_filter = TaskFilter(status=status, owner=owner_node, kind=kind)
            return [t.to_dict() for t in self._svc.tasks.list_tasks_for(actor.ref, task_filter)]

        return self._run(fn, session)

    def task_get(self, task_id: str, session: str | None = None) -> CallToolResult:
        """Read one task you may see."""
        return self._run(lambda actor: self._svc.tasks.get_task_for(actor.ref, task_id).to_dict(), session)

    def task_create(
        self,
        title: str,
        objective: str,
        acceptance: Any,
        kind: str,
        risk_tier: str,
        idempotency_key: str,
        priority: int = 100,
        session: str | None = None,
    ) -> CallToolResult:
        """Create a DRAFT task in the active project; the same idempotency_key returns the same task."""

        def fn(actor: Actor) -> Any:
            fields = TaskFields(
                kind=kind,
                title=title,
                objective=objective,
                acceptance=acceptance,
                risk_tier=risk_tier,
                priority=priority,
            )
            task = self._svc.tasks.create_task(
                actor.ref, self._active_project(), fields, idempotency_key=idempotency_key
            )
            return task.to_dict()

        return self._run(fn, session)

    def task_assign(
        self,
        task_id: str,
        owner_identity: str,
        expected_version: int,
        idempotency_key: str,
        session: str | None = None,
    ) -> CallToolResult:
        """Assign a READY task to the node with this identity."""

        def fn(actor: Actor) -> Any:
            if not idempotency_key.strip():
                raise DomainValidationError("idempotency_key must be a non-empty string")
            node = self._svc.nodes.resolve(owner_identity)
            task = self._svc.tasks.assign(
                actor.ref, task_id, node.id, node.provider, expected_version, idempotency_key
            )
            return task.to_dict()

        return self._run(fn, session)

    def task_set_participants(
        self,
        task_id: str,
        identities: list[str],
        expected_version: int,
        idempotency_key: str,
        session: str | None = None,
    ) -> CallToolResult:
        """Replace the participants of a task with the nodes of these identities."""

        def fn(actor: Actor) -> Any:
            if not idempotency_key.strip():
                raise DomainValidationError("idempotency_key must be a non-empty string")
            node_ids = [self._svc.nodes.resolve(identity).id for identity in identities]
            task = self._svc.tasks.set_participants(
                actor.ref, task_id, node_ids, expected_version, idempotency_key
            )
            return task.to_dict()

        return self._run(fn, session)

    def task_transition(
        self,
        task_id: str,
        to: str,
        expected_version: int,
        idempotency_key: str,
        reason: str | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Move a task to another status; the hub checks the state machine and your permission."""
        return self._run(
            lambda actor: self._svc.tasks.transition(
                actor.ref, task_id, to, expected_version, reason=reason, idempotency_key=idempotency_key
            ).to_dict(),
            session,
        )

    # ------------------------------------------------------------------ attempts

    def attempt_start(
        self, task_id: str, expected_version: int, idempotency_key: str, session: str | None = None
    ) -> CallToolResult:
        """Start a new attempt on a task you own."""

        def fn(actor: Actor) -> Any:
            try:
                res = self._svc.tasks.start_attempt(
                    actor.ref, task_id, None, expected_version, idempotency_key
                )
            except AttemptLimitReached as exc:
                # The failed operation has rolled back; the escalation is its own transaction (H2.08).
                escalation = self._svc.escalations.raise_for_attempt_limit(
                    actor.ref, exc.task_id, exc.failed, exc.limit
                )
                raise AttemptLimitReached(exc.task_id, exc.failed, exc.limit, escalation.id) from exc
            return res.to_dict()

        return self._run(fn, session)

    def attempt_submit_candidate(
        self,
        task_id: str,
        attempt_id: str,
        revision: str,
        expected_version: int,
        idempotency_key: str,
        session: str | None = None,
    ) -> CallToolResult:
        """Close the attempt with a candidate revision and move the task to AWAITING_REVIEW."""
        return self._run(
            lambda actor: self._svc.tasks.submit_candidate(
                actor.ref, task_id, attempt_id, revision, expected_version, idempotency_key
            ).to_dict(),
            session,
        )

    def attempt_fail(
        self,
        task_id: str,
        attempt_id: str,
        reason: str,
        expected_version: int,
        idempotency_key: str,
        session: str | None = None,
    ) -> CallToolResult:
        """Close the attempt as failed, with a reason."""
        return self._run(
            lambda actor: self._svc.tasks.fail_attempt(
                actor.ref, task_id, attempt_id, reason, expected_version, idempotency_key
            ).to_dict(),
            session,
        )

    # ------------------------------------------------------------------ reviews

    def review_submit(
        self,
        task_id: str,
        revision: str,
        verdict: str,
        summary: str,
        expected_version: int,
        idempotency_key: str,
        findings: list[dict[str, Any]] | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Review the task's latest candidate: verdict approve or changes_requested, with findings
        [{severity: blocking|major|minor|nit, file?, line?, text}]. You must be a participant, not the owner.
        """
        return self._run(
            lambda actor: self._svc.reviews.submit_review(
                actor.ref,
                task_id,
                revision,
                verdict,
                summary,
                findings or [],
                expected_version,
                idempotency_key,
            ).to_dict(),
            session,
        )

    def review_list(self, task_id: str, session: str | None = None) -> CallToolResult:
        """List the reviews of a task you may read, oldest first."""
        return self._run(
            lambda actor: [r.to_dict() for r in self._svc.reviews.list_reviews(actor.ref, task_id)], session
        )

    def task_accept(
        self,
        task_id: str,
        revision: str,
        expected_version: int,
        idempotency_key: str,
        merged_revision: str | None = None,
        override_reason: str | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Accept the reviewed candidate revision (owner or controller). Only the owner may pass
        override_reason to bypass the review gate.
        """
        return self._run(
            lambda actor: self._svc.reviews.accept_task(
                actor.ref,
                task_id,
                revision,
                expected_version,
                merged_revision,
                override_reason,
                idempotency_key=idempotency_key,
            ).to_dict(),
            session,
        )

    # ------------------------------------------------------------------ messages

    def message_send(
        self,
        body: dict[str, Any],
        idempotency_key: str,
        to: str | None = None,
        recipient_identity: str | None = None,
        type: str = "message",
        task_id: str | None = None,
        reply_to: str | None = None,
        correlation_id: str | None = None,
        expected_response: str = "answer",
        revision: str | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Send a message to `to` (an address such as `project/name`, a bare name in your project, or
        `owner`). Give `reply_to` (a message delivered to you) to answer it: `to` and `correlation_id`
        then default to its sender and thread. A `task_id` is optional; the task types need one. The
        sender is you; the key makes retries safe. The result says `state: PENDING` (stored, not read).
        """

        def fn(actor: Actor) -> Any:
            if to is not None and recipient_identity is not None and to != recipient_identity:
                raise DomainValidationError("give `to` or `recipient_identity`, not two different values")
            return self._svc.messages.send(
                actor.ref,
                to if to is not None else recipient_identity,
                type,
                task_id,
                correlation_id,
                revision,
                body,
                expected_response,
                reply_to=reply_to,
                idempotency_key=idempotency_key,
            ).to_dict()

        return self._run(fn, session)

    def message_status(self, message_id: str, session: str | None = None) -> CallToolResult:
        """What became of a message you sent: delivery state, attempts and times (sender only)."""
        return self._run(lambda actor: self._svc.messages.message_status(actor.ref, message_id), session)

    def inbox_receive(
        self,
        idempotency_key: str,
        max: int = 10,
        visibility_seconds: int = 300,
        claim_seed: str | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Claim up to `max` messages for `visibility_seconds` (1-3600, default 300). Ack each with its
        claim_token or it is redelivered.
        """
        return self._run(
            lambda actor: {
                "deliveries": [
                    d.to_dict()
                    for d in self._svc.deliveries.receive(
                        actor.ref,
                        max=max,
                        visibility_seconds=visibility_seconds,
                        idempotency_key=idempotency_key,
                        claim_seed=claim_seed,
                    )
                ]
            },
            session,
        )

    async def inbox_wait(
        self, session: str | None = None, timeout_seconds: int | None = None
    ) -> CallToolResult:
        """Wait until you have mail or the timeout passes (at most the hub's cap).
        Returns `pending` and `waited_seconds`. It claims nothing: call inbox_receive next.
        Your app drops a call that waits longer than its limit: keep `timeout_seconds` at or below
        `safe_wait_seconds` (given by whoami, session_join and every result of this tool; without a
        value, the app has no known limit). A longer request is still honored up to the hub's cap,
        and the result then carries a `warning`.
        """
        try:
            svc = self._svc
            actor = svc.sessions.actor_for_call(current_actor(), session)
            authorize(actor, Operation.INBOX_WAIT, Context(recipient_node=actor.node_id))
            cap = svc.inbox_wait_max_seconds
            guidance = _wait_guidance(svc, actor.provider)
            safe = guidance["safe_wait_seconds"]
            if timeout_seconds is None:
                timeout_seconds = min(_DEFAULT_WAIT_SECONDS, cap, safe or cap)
            if not 1 <= timeout_seconds <= cap:
                raise DomainValidationError(f"timeout_seconds must be between 1 and {cap}")
            node_id = actor.node_id
            acting = actor.ref
            pending, waited = await svc.inbox.wait_for_mail(
                node_id,
                lambda: _pending_while_bound(svc, acting),
                timeout_seconds,
            )
        except DomainError as exc:
            return error_result(exc)
        result: dict[str, Any] = {"pending": pending, "waited_seconds": waited}
        if safe is not None:
            result["safe_wait_seconds"] = safe
            if timeout_seconds > safe:
                result["warning"] = (
                    f"timeout_seconds {timeout_seconds} is above the safe wait of {safe} s for your app; "
                    "the app may drop the call. Use safe_wait_seconds or less."
                )
        return ok_result(result)

    def message_ack(
        self,
        delivery_id: str,
        claim_token: str,
        expected_version: int,
        idempotency_key: str,
        session: str | None = None,
    ) -> CallToolResult:
        """Acknowledge a claimed delivery."""
        return self._run(
            lambda actor: self._svc.deliveries.ack(
                actor.ref, delivery_id, claim_token, expected_version, idempotency_key
            ).to_dict(),
            session,
        )

    def message_extend(
        self,
        delivery_id: str,
        claim_token: str,
        seconds: int,
        expected_version: int,
        idempotency_key: str,
        session: str | None = None,
    ) -> CallToolResult:
        """Extend the claim on a delivery you are still working on (3600 s in total at most)."""
        return self._run(
            lambda actor: self._svc.deliveries.extend(
                actor.ref, delivery_id, claim_token, seconds, expected_version, idempotency_key
            ).to_dict(),
            session,
        )

    # ------------------------------------------------------------------ escalations

    def escalate(
        self,
        task_id: str,
        audience: str,
        question: str,
        idempotency_key: str,
        options: list[Any] | None = None,
        recommendation: str | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Ask the controller or the owner a question about a task; give options and a recommendation."""
        return self._run(
            lambda actor: self._svc.escalations.raise_escalation(
                actor.ref,
                task_id,
                audience,
                question,
                options,
                recommendation,
                idempotency_key=idempotency_key,
            ).to_dict(),
            session,
        )

    def escalation_list(self, state: str | None = None, session: str | None = None) -> CallToolResult:
        """List escalations (owner and controller only), optionally by state."""
        return self._run(
            lambda actor: [
                e.to_dict() for e in self._svc.escalations.list_escalations(actor.ref, state=state)
            ],
            session,
        )

    def escalation_resolve(
        self,
        escalation_id: str,
        resolution: str,
        expected_version: int,
        idempotency_key: str,
        session: str | None = None,
    ) -> CallToolResult:
        """Resolve an escalation addressed to you."""
        return self._run(
            lambda actor: self._svc.escalations.resolve(
                actor.ref, escalation_id, resolution, expected_version, idempotency_key
            ).to_dict(),
            session,
        )

    # ------------------------------------------------------------------ events

    def events_read(
        self,
        cursor: int = 0,
        entity: str | None = None,
        entity_id: str | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Read events after `cursor` that you may see; pass next_cursor to continue."""

        def fn(actor: Actor) -> Any:
            if cursor < 0:
                raise DomainValidationError("cursor must be >= 0")
            with self._svc.store.read() as rx:
                page = read_events_for(
                    rx,
                    actor.ref,
                    cursor_seq=cursor,
                    entity=entity,
                    entity_id=entity_id,
                    limit=_EVENTS_PAGE,
                )
            return {"events": [asdict(e) for e in page.events], "next_cursor": page.next_cursor}

        return self._run(fn, session)

    # ------------------------------------------------------------------ artifacts

    def artifact_publish(
        self,
        kind: str,
        idempotency_key: str,
        content_text: str | None = None,
        content_base64: str | None = None,
        task_id: str | None = None,
        revision: str | None = None,
        meta: dict[str, Any] | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Store an artifact from exactly one of content_text or content_base64."""

        def fn(actor: Actor) -> Any:
            if (content_text is None) == (content_base64 is None):
                raise DomainValidationError("give exactly one of content_text and content_base64")
            if content_text is not None:
                data = content_text.encode("utf-8")
            else:
                assert content_base64 is not None
                try:
                    data = base64.b64decode(content_base64, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise DomainValidationError("content_base64 is not valid base64") from exc
            artifact = self._svc.artifacts.put(
                actor.ref,
                data,
                kind,
                meta=meta,
                task_id=task_id,
                revision=revision,
                idempotency_key=idempotency_key,
            )
            return artifact.to_dict()

        return self._run(fn, session)

    def artifact_get(self, artifact_id: str, session: str | None = None) -> CallToolResult:
        """Artifact metadata, plus the content as content_text when it is UTF-8 and at most 256 KiB."""

        def fn(actor: Actor) -> Any:
            artifact = self._svc.artifacts.get_for(actor.ref, artifact_id)
            result = artifact.to_dict()
            if artifact.size <= MAX_INLINE_CONTENT_BYTES:
                with contextlib.suppress(UnicodeDecodeError):  # binary content: metadata only
                    result["content_text"] = self._svc.artifacts.read_bytes(artifact_id).decode("utf-8")
            return result

        return self._run(fn, session)

    # ------------------------------------------------------------------ agents, sessions, providers, routing

    def agent_create(
        self,
        identity: str,
        role: str,
        profile: str,
        mode: str,
        idempotency_key: str,
        runner: str | None = None,
        workdir: str | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Create an agent (a specialist node plus its agent row); headless needs a runner and workdir."""
        return self._run(
            lambda actor: self._svc.agents.create(
                actor.ref, identity, role, profile, mode, runner, workdir, idempotency_key=idempotency_key
            ),
            session,
        )

    def agent_update(
        self,
        identity: str,
        expected_version: int,
        idempotency_key: str,
        role: str | None = None,
        profile: str | None = None,
        mode: str | None = None,
        runner: str | None = None,
        workdir: str | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Change an agent's role, profile, mode or placement; fields you leave out stay as they are."""
        return self._run(
            lambda actor: self._svc.agents.update(
                actor.ref,
                identity,
                expected_version,
                role=role,
                profile=profile,
                mode=mode,
                runner=runner,
                workdir=workdir,
                idempotency_key=idempotency_key,
            ),
            session,
        )

    def agent_pause(
        self, identity: str, expected_version: int, idempotency_key: str, session: str | None = None
    ) -> CallToolResult:
        """Stop new runs of an agent."""
        return self._run(
            lambda actor: self._svc.agents.pause(
                actor.ref, identity, expected_version, idempotency_key=idempotency_key
            ),
            session,
        )

    def agent_resume(
        self, identity: str, expected_version: int, idempotency_key: str, session: str | None = None
    ) -> CallToolResult:
        """Let a paused agent run again."""
        return self._run(
            lambda actor: self._svc.agents.resume(
                actor.ref, identity, expected_version, idempotency_key=idempotency_key
            ),
            session,
        )

    def agent_retire(
        self, identity: str, expected_version: int, idempotency_key: str, session: str | None = None
    ) -> CallToolResult:
        """Retire an agent: its token is revoked and its sessions archived; its tasks are kept."""
        return self._run(
            lambda actor: self._svc.agents.retire(
                actor.ref, identity, expected_version, idempotency_key=idempotency_key
            ),
            session,
        )

    def agent_list(
        self,
        role: str | None = None,
        provider: str | None = None,
        status: str | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """List agents, optionally by role, provider or status."""
        return self._run(
            lambda actor: self._svc.agents.list_agents(actor.ref, role, provider, status), session
        )

    def agent_get(self, identity: str, session: str | None = None) -> CallToolResult:
        """One agent with its current run, sessions and last five runs."""
        return self._run(lambda actor: self._svc.agents.get(actor.ref, identity), session)

    def session_list(self, identity: str | None = None, session: str | None = None) -> CallToolResult:
        """Sessions you may read: your own, or those of the agent with this identity."""
        return self._run(lambda actor: self._svc.agents.list_sessions(actor.ref, identity), session)

    def session_archive(
        self, session_id: str, expected_version: int, idempotency_key: str, session: str | None = None
    ) -> CallToolResult:
        """Archive a session so it is never resumed (not while a run is in progress)."""
        return self._run(
            lambda actor: self._svc.agents.archive_session(
                actor.ref, session_id, expected_version, idempotency_key=idempotency_key
            ),
            session,
        )

    def provider_status(self, session: str | None = None) -> CallToolResult:
        """The status of every provider: available, paused, exhausted or unknown."""
        return self._run(lambda actor: self._svc.providers.status(actor.ref), session)

    def provider_set(
        self,
        provider: str,
        state: str,
        reason: str,
        expected_version: int,
        idempotency_key: str,
        until: str | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Set a provider's status; the controller may only set paused and available."""
        return self._run(
            lambda actor: self._svc.providers.set(
                actor.ref,
                provider,
                state,
                until,
                reason,
                expected_version,
                idempotency_key=idempotency_key,
            ),
            session,
        )

    def task_route(
        self,
        task_id: str,
        role: str,
        expected_version: int,
        idempotency_key: str,
        session: str | None = None,
    ) -> CallToolResult:
        """Assign a READY or ASSIGNED task to the best eligible agent of a role."""
        return self._run(
            lambda actor: self._svc.routing.route(
                actor.ref, task_id, role, expected_version, idempotency_key=idempotency_key
            ),
            session,
        )

    # ------------------------------------------------------------------ projects, roles, participants

    def project_register(
        self, project_dir: str, idempotency_key: str, name: str | None = None, session: str | None = None
    ) -> CallToolResult:
        """Register the project that contains `project_dir` (its Git root, so every worktree maps to
        one project). The same root returns the existing project. `name` defaults to the folder name.
        """
        return self._run(
            lambda actor: self._svc.projects.register(
                actor.ref, project_dir, name, idempotency_key=idempotency_key
            ),
            session,
            required=False,
        )

    def project_list(self, include_retired: bool = False, session: str | None = None) -> CallToolResult:
        """Every registered project (`state`, `version`); `include_retired` adds retired ones."""
        return self._run(
            lambda actor: self._svc.projects.list_projects(actor.ref, include_retired=include_retired),
            session,
            required=False,
        )

    def project_update(
        self,
        project: str,
        project_dir: str,
        expected_version: int,
        idempotency_key: str,
        session: str | None = None,
    ) -> CallToolResult:
        """Move `project` to the root that contains `project_dir`. Needs the `expected_version` from
        project_list; the root must follow the registration rules and belong to no other project. The
        owner, or a participant whose role has `manage` in this project, may call it.
        """
        return self._run(
            lambda actor: self._svc.projects.update(
                actor.ref, project, project_dir, expected_version, idempotency_key=idempotency_key
            ),
            session,
            required=False,
        )

    def project_remove(
        self, project: str, expected_version: int, idempotency_key: str, session: str | None = None
    ) -> CallToolResult:
        """Retire `project`: its name and root are freed for a later project_register, nothing is deleted.
        Refused (with the list) while it has participants that are not retired or open tasks; retire
        its participants first. The owner, or a `manage` participant of this project, may call it.
        """
        return self._run(
            lambda actor: self._svc.projects.remove(
                actor.ref, project, expected_version, idempotency_key=idempotency_key
            ),
            session,
            required=False,
        )

    def role_define(
        self,
        project: str,
        name: str,
        instructions: str,
        idempotency_key: str,
        manage: bool = False,
        expected_version: int | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Create a role of a project, or update it with `expected_version`. `manage` lets its holders
        define roles and retire participants. While a project has no role, anyone may define the first,
        including an app that has not joined yet (the domain checks that rule in its transaction).
        """
        return self._run(
            lambda actor: self._svc.roles.define(
                actor.ref,
                project,
                name,
                instructions,
                manage,
                expected_version,
                idempotency_key=idempotency_key,
            ),
            session,
            required=False,
        )

    def role_list(self, project: str, session: str | None = None) -> CallToolResult:
        """The roles of a project; instructions are shown to its participants and the owner."""
        return self._run(
            lambda actor: self._svc.roles.list_roles(actor.ref, project), session, required=False
        )

    def participant_list(
        self, project: str, include_retired: bool = False, session: str | None = None
    ) -> CallToolResult:
        """The participants of a project: address, role, mode, provider, status, pending count and
        whether one is waiting now.
        """
        return self._run(
            lambda actor: self._svc.participants.list_participants(actor.ref, project, include_retired),
            session,
            required=False,
        )

    def participant_add(
        self,
        project: str,
        name: str,
        role: str,
        runner: str,
        workdir: str,
        idempotency_key: str,
        profile: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        approval: str = "workspace",
        max_turn_minutes: int = 30,
        session_policy: str = "fresh",
        session: str | None = None,
    ) -> CallToolResult:
        """Add a headless participant `<project>/<name>` that the runner starts when it has mail. `role` is a
        role of the project. Give either `profile` (a catalog profile) or `provider`, `model` and `effort`
        (checked against the catalog's providers; no profile entry is needed). `runner` is a runner identity
        and `workdir` a directory under its workdir roots. `approval` is read_only, workspace or full (full
        is owner-only); `session_policy` is fresh (a new provider session per run) or resume. Needs
        `manage` in the project.
        """
        return self._run(
            lambda actor: self._svc.agents.add_participant(
                actor.ref,
                project,
                name,
                role,
                profile,
                runner,
                workdir,
                approval,
                max_turn_minutes,
                session_policy,
                provider=provider,
                model=model,
                effort=effort,
                idempotency_key=idempotency_key,
            ),
            session,
        )

    def participant_remove(
        self,
        address: str,
        idempotency_key: str,
        expected_version: int | None = None,
        session: str | None = None,
    ) -> CallToolResult:
        """Retire a participant of a project (a `manage` participant of it, or the owner). A headless
        participant needs the `expected_version` you read with agent_get.
        """
        return self._run(
            lambda actor: self._svc.participants.remove(
                actor.ref, address, idempotency_key=idempotency_key, expected_version=expected_version
            ),
            session,
        )

    # ------------------------------------------------------------------ helpers

    def _active_project(self) -> str:
        name = self._svc.config.project.name
        with self._svc.store.read() as rx:
            row = rx.fetchone("SELECT id FROM projects WHERE name = ?", (name,))
        if row is None:
            raise NotFound("project", name)
        return str(row["id"])


TOOL_NAMES = (
    "whoami",
    "session_join",
    "session_leave",
    "inbox_wait",
    "task_list",
    "task_get",
    "task_create",
    "task_assign",
    "task_set_participants",
    "task_transition",
    "attempt_start",
    "attempt_submit_candidate",
    "attempt_fail",
    "message_send",
    "message_status",
    "inbox_receive",
    "message_ack",
    "message_extend",
    "escalate",
    "escalation_list",
    "escalation_resolve",
    "events_read",
    "artifact_publish",
    "artifact_get",
    "review_submit",
    "review_list",
    "task_accept",
    "catalog_get",
    "catalog_validate",
    "catalog_apply",
    "agent_create",
    "agent_update",
    "agent_pause",
    "agent_resume",
    "agent_retire",
    "agent_list",
    "agent_get",
    "session_list",
    "session_archive",
    "provider_status",
    "provider_set",
    "task_route",
    "project_register",
    "project_list",
    "project_update",
    "project_remove",
    "role_define",
    "role_list",
    "participant_list",
    "participant_add",
    "participant_remove",
)


def tool_functions(build: Callable[[], Services]) -> dict[str, Callable[..., Any]]:
    """The tool callables by tool name; each call builds its services from the live catalog."""
    tools = HubTools(build)
    return {name: getattr(tools, name) for name in TOOL_NAMES}
