"""FastAPI dependency providers for the Trishul Agent Hub REST API."""

from fastapi import Depends, Request

from trishul_agent_hub.auth.app_credentials import AppCredentialService
from trishul_agent_hub.auth.nodes import NodeService
from trishul_agent_hub.auth.permissions import Actor
from trishul_agent_hub.auth.tokens import TokenService
from trishul_agent_hub.clock import Clock
from trishul_agent_hub.config.schemas import ProjectConfig
from trishul_agent_hub.domain.agents import AgentService
from trishul_agent_hub.domain.artifacts import ArtifactService
from trishul_agent_hub.domain.catalog import CatalogProvider, CatalogService
from trishul_agent_hub.domain.participants import ParticipantService
from trishul_agent_hub.domain.projects import ProjectService
from trishul_agent_hub.domain.providers import ProviderService
from trishul_agent_hub.domain.reviews import ReviewService
from trishul_agent_hub.domain.roles import RoleService
from trishul_agent_hub.domain.routing import RoutingService
from trishul_agent_hub.domain.runs import RunService
from trishul_agent_hub.domain.sessions_join import SessionService
from trishul_agent_hub.domain.tasks import TaskService
from trishul_agent_hub.errors import Forbidden, NotFound, Unauthenticated
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.deliveries import DeliveryService
from trishul_agent_hub.messaging.escalations import EscalationService
from trishul_agent_hub.messaging.messages import MessageService
from trishul_agent_hub.settings import HubSettings
from trishul_agent_hub.store.db import Store


def get_store(request: Request) -> Store:
    """Return the Store instance from application state."""
    store: Store = request.app.state.store
    return store


def get_clock(request: Request) -> Clock:
    """Return the Clock instance from application state."""
    clock: Clock = request.app.state.clock
    return clock


def get_ids(request: Request) -> IdFactory:
    """Return the IdFactory instance from application state."""
    ids: IdFactory = request.app.state.ids
    return ids


def get_settings(request: Request) -> HubSettings:
    """Return the HubSettings instance from application state."""
    settings: HubSettings = request.app.state.settings
    return settings


def get_claim_key(request: Request) -> bytes:
    """Return the hub's claim key loaded at startup (never exposed in a response)."""
    claim_key: bytes = request.app.state.claim_key
    return claim_key


def get_catalog_provider(request: Request) -> CatalogProvider:
    """Return the live-catalog provider from application state."""
    provider: CatalogProvider = request.app.state.catalog
    return provider


def get_config(provider: CatalogProvider = Depends(get_catalog_provider)) -> ProjectConfig:
    """Return the live catalog's configuration (read per request; AV.6)."""
    return provider.current().config


def get_catalog_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
    provider: CatalogProvider = Depends(get_catalog_provider),
) -> CatalogService:
    """Provide a CatalogService over the live-catalog provider."""
    return CatalogService(store, clock, ids, provider)


def get_task_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
    config: ProjectConfig = Depends(get_config),
) -> TaskService:
    """Provide a TaskService instance wired with the configured role task kinds."""
    roles = {name: tuple(role.task_kinds) for name, role in config.roles.roles.items()}
    return TaskService(store, clock, ids, roles=roles)


def get_review_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
    config: ProjectConfig = Depends(get_config),
    tasks: TaskService = Depends(get_task_service),
) -> ReviewService:
    """Provide a ReviewService with the configured cross-provider tiers."""
    return ReviewService(
        store, clock, ids, tasks, cross_provider_tiers=config.routing.review_rules.cross_provider_required
    )


def get_artifact_service(
    store: Store = Depends(get_store),
    settings: HubSettings = Depends(get_settings),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
) -> ArtifactService:
    """Provide an ArtifactService instance."""
    return ArtifactService(
        store=store,
        data_dir=settings.data_dir,
        clock=clock,
        ids=ids,
        max_artifact_bytes=settings.max_artifact_bytes,
    )


def get_agent_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
    provider: CatalogProvider = Depends(get_catalog_provider),
) -> AgentService:
    """Provide an AgentService over the live catalog."""
    return AgentService(store, clock, ids, provider)


def get_provider_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
    provider: CatalogProvider = Depends(get_catalog_provider),
) -> ProviderService:
    """Provide a ProviderService over the live catalog."""
    return ProviderService(store, clock, ids, provider)


def get_run_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
    provider: CatalogProvider = Depends(get_catalog_provider),
    settings: HubSettings = Depends(get_settings),
) -> RunService:
    """Provide a RunService with the configured limit pause."""
    return RunService(store, clock, ids, provider, limit_pause_minutes=settings.limit_pause_minutes)


def get_routing_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
    provider: CatalogProvider = Depends(get_catalog_provider),
    tasks: TaskService = Depends(get_task_service),
) -> RoutingService:
    """Provide a RoutingService over the live catalog."""
    return RoutingService(store, clock, ids, provider, tasks)


def get_project_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
) -> ProjectService:
    """Provide a ProjectService."""
    return ProjectService(store, clock, ids)


def get_role_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
) -> RoleService:
    """Provide a RoleService."""
    return RoleService(store, clock, ids)


def get_participant_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
) -> ParticipantService:
    """Provide a ParticipantService."""
    return ParticipantService(store, clock, ids)


def get_token_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
) -> TokenService:
    """Provide a TokenService instance."""
    return TokenService(store, clock, ids)


def get_node_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
    config: ProjectConfig = Depends(get_config),
) -> NodeService:
    """Provide a NodeService instance."""
    return NodeService(store, clock, ids, config)


def get_message_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
    settings: HubSettings = Depends(get_settings),
) -> MessageService:
    """Provide a MessageService with the configured exchange limit."""
    return MessageService(store, clock, ids, exchange_limit=settings.exchange_limit)


def get_delivery_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
    settings: HubSettings = Depends(get_settings),
    claim_key: bytes = Depends(get_claim_key),
) -> DeliveryService:
    """Provide a DeliveryService with the configured delivery attempt limit and the hub claim key."""
    return DeliveryService(
        store, clock, ids, max_delivery_attempts=settings.max_delivery_attempts, claim_key=claim_key
    )


def get_escalation_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
) -> EscalationService:
    """Provide an EscalationService."""
    return EscalationService(store, clock, ids)


def current_actor(request: Request, tokens: TokenService = Depends(get_token_service)) -> str:
    """Return the node of the request's bearer token as an ``ActingNode`` (H2.01, PLAN_V2 section 5.2).

    The value is the node id string and also carries ``run_id`` when the credential is a run
    token, so services that emit events record the run. The identity comes only from the
    credential. A missing, malformed, unknown or revoked token raises ``Unauthenticated`` (401)
    before any route logic runs.
    """
    return current_principal(request, tokens).ref


def current_principal(request: Request, tokens: TokenService = Depends(get_token_service)) -> Actor:
    """The authenticated ``Actor`` (node row facts plus ``run_id``) of the request's bearer token.

    App credentials act only through the MCP endpoint, where a session names the participant
    (messenger.md section 6.2); the REST routes refuse them.
    """
    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not credentials.strip():
        raise Unauthenticated("a bearer token is required")
    actor = tokens.authenticate(credentials.strip())
    if actor.app_credential_id is not None:
        raise Forbidden("rest", "app credentials are for the MCP endpoint, not the REST API")
    return actor


def get_app_credential_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
) -> AppCredentialService:
    """Provide an AppCredentialService."""
    return AppCredentialService(store, clock, ids)


def get_session_service(
    store: Store = Depends(get_store),
    clock: Clock = Depends(get_clock),
    ids: IdFactory = Depends(get_ids),
    claim_key: bytes = Depends(get_claim_key),
) -> SessionService:
    """Provide a SessionService with the hub claim key (for session handles)."""
    return SessionService(store, clock, ids, claim_key)


def get_active_project(
    store: Store = Depends(get_store),
    config: ProjectConfig = Depends(get_config),
) -> str:
    """Return the project id corresponding to the loaded project config."""
    with store.read() as rx:
        row = rx.fetchone("SELECT id FROM projects WHERE name = ?", (config.project.name,))
        if row is not None:
            return str(row["id"])
    raise NotFound("project", config.project.name)
