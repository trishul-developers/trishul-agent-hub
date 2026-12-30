"""The catalog service: live catalog, validation, apply and bootstrap (PLAN_V2 section 4).

``catalog_versions.body`` is the only copy of the catalog. ``CatalogProvider`` reads the highest
version on every call and re-parses only when that version changes, so REST requests and MCP
tool calls always see the live catalog without a restart (AV.6).

An apply runs in one write transaction: validation, the in-use and owner-only checks, the new
version row and its ``catalog.applied`` event (AV.7). An apply whose canonical body equals the
live body writes nothing (ruling R-P6a-6).
"""

import json
import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trishul_agent_hub.auth.permissions import Actor, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock
from trishul_agent_hub.config.catalog import body_sha256, canonical_json, render_yaml_files, to_body
from trishul_agent_hub.config.loader import build_catalog, parse_yaml_text, read_catalog_dir
from trishul_agent_hub.config.schemas import YAML_FILES, ProjectConfig
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.domain.task_states import TERMINAL
from trishul_agent_hub.errors import (
    CatalogInUse,
    CatalogInvalid,
    CatalogTooLarge,
    CatalogVersionConflict,
    ConfigError,
    ConfigIssue,
    DomainValidationError,
    NotFound,
    OwnerApprovalRequired,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.escalations import create_escalation
from trishul_agent_hub.messaging.records import ENTITY_CATALOG, Writer, require_text
from trishul_agent_hub.platform import normalise_path
from trishul_agent_hub.store.db import Rx, Store, Tx

_log = logging.getLogger("trishul_agent_hub.catalog")

OWNER_ONLY_SUMMARY_LIMIT = 8 * 1024
CATALOG_SIZE_LIMIT = 1024 * 1024
_OP_APPLY = "catalog.apply"
_CARDS = "cards/"
_TERMINAL_STATUSES = tuple(sorted(s.value for s in TERMINAL))


@dataclass(frozen=True)
class LiveCatalog:
    """The highest catalog version: its body, hash and the validated configuration."""

    version: int
    sha256: str
    body: dict[str, Any]
    config: ProjectConfig


def _read_latest(db: Rx | Tx) -> LiveCatalog | None:
    row = db.fetchone("SELECT version, sha256, body FROM catalog_versions ORDER BY version DESC LIMIT 1")
    if row is None:
        return None
    body = json.loads(row["body"])
    return LiveCatalog(row["version"], row["sha256"], body, _config_from_body(body))


def _config_from_body(body: Mapping[str, Any]) -> ProjectConfig:
    sources = {name: body["files"][name] for name in YAML_FILES}
    return build_catalog(sources, body["cards"])


class CatalogProvider:
    """Reads the live catalog per call; caches the parsed configuration per version."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._lock = threading.Lock()
        self._cached: LiveCatalog | None = None

    def current(self) -> LiveCatalog:
        """The live catalog. Raises ``NotFound`` when no catalog has been imported yet."""
        with self._store.read() as rx:
            row = rx.fetchone("SELECT version FROM catalog_versions ORDER BY version DESC LIMIT 1")
            if row is None:
                raise NotFound("catalog", "live")
            version = int(row["version"])
            with self._lock:
                cached = self._cached
            if cached is not None and cached.version == version:
                return cached
            live = _read_latest(rx)
        assert live is not None
        with self._lock:
            if self._cached is None or self._cached.version < live.version:
                self._cached = live
        return live


def _held_roles(db: Rx | Tx) -> dict[str, list[str]]:
    """Roles held by a live node, or by the owner of a task that is not finished (R-P6a-4)."""
    held: dict[str, list[str]] = {}
    for row in db.fetchall(
        "SELECT role, identity FROM nodes "
        "WHERE role IS NOT NULL AND status != 'retired' AND revoked_at IS NULL"
    ):
        held.setdefault(row["role"], []).append(f"node {row['identity']}")
    placeholders = ", ".join("?" for _ in _TERMINAL_STATUSES)
    for row in db.fetchall(
        "SELECT n.role AS role, n.identity AS identity FROM tasks t "
        "JOIN nodes n ON n.id = t.owner_node "
        f"WHERE n.role IS NOT NULL AND t.status NOT IN ({placeholders})",
        _TERMINAL_STATUSES,
    ):
        held.setdefault(row["role"], []).append(f"task owner {row['identity']}")
    return {role: sorted(set(holders)) for role, holders in held.items()}


@dataclass(frozen=True)
class _AgentUse:
    """A live agent's catalog references: its profile and the role it holds."""

    identity: str
    role: str | None
    profile: str
    provider: str | None = None
    model: str | None = None  # set for a participant that named its model directly (no catalog profile)
    effort: str | None = None


def _live_agents(db: Rx | Tx) -> list[_AgentUse]:
    """Agents that are not retired (R-P6a-4: ``agents.profile`` and the pool through the agent's role)."""
    return [
        _AgentUse(row["identity"], row["role"], row["profile"], row["provider"], row["model"], row["effort"])
        for row in db.fetchall(
            "SELECT n.identity AS identity, n.role AS role, a.profile AS profile, n.provider AS provider, "
            "a.model AS model, a.effort AS effort FROM agents a "
            "JOIN nodes n ON n.id = a.node_id WHERE a.status <> 'retired' ORDER BY n.identity"
        )
    ]


def _agent_problems(
    agents: list[_AgentUse],
    roles_raw: Mapping[str, Any],
    pools_raw: Mapping[str, Any],
    profiles_raw: Mapping[str, Any],
    providers_raw: Mapping[str, Any],
) -> list[tuple[str, list[str]]]:
    """Replacements that remove an agent's profile or model, or drop its profile from its role's pool."""
    problems: list[tuple[str, list[str]]] = []
    for agent in agents:
        holder = [f"agent {agent.identity}"]
        if agent.model is not None:
            provider_raw = providers_raw.get(agent.provider) if agent.provider is not None else None
            models = provider_raw.get("models") if isinstance(provider_raw, Mapping) else None
            model_raw = models.get(agent.model) if isinstance(models, Mapping) else None
            efforts = model_raw.get("efforts") if isinstance(model_raw, Mapping) else None
            if not isinstance(efforts, list) or agent.effort not in efforts:
                problems.append(
                    (
                        f"model '{agent.model}' with effort '{agent.effort}' of provider '{agent.provider}' "
                        f"is removed while agent '{agent.identity}' uses it",
                        holder,
                    )
                )
            continue
        if agent.profile not in profiles_raw:
            problems.append(
                (f"profile '{agent.profile}' is removed while agent '{agent.identity}' uses it", holder)
            )
            continue
        role_raw = roles_raw.get(agent.role) if agent.role is not None else None
        if not isinstance(role_raw, Mapping):
            continue
        pool_name = role_raw.get("pool")
        members = pools_raw.get(pool_name) if isinstance(pool_name, str) else None
        if isinstance(members, list) and agent.profile not in members:
            problems.append(
                (
                    f"profile '{agent.profile}' leaves pool '{pool_name}' while agent '{agent.identity}' "
                    f"(role '{agent.role}') uses it",
                    holder,
                )
            )
    return problems


def _in_use_problems(
    held: Mapping[str, list[str]],
    live: ProjectConfig,
    sources: Mapping[str, Mapping[str, Any] | None],
    agents: list[_AgentUse],
) -> list[tuple[str, list[str]]]:
    """Removals that break held roles or live agents, judged on the raw replacement (before validation)."""
    roles_raw = _section(sources, "roles.yaml", "roles")
    pools_raw = _section(sources, "pools.yaml", "pools")
    profiles_raw = _section(sources, "profiles.yaml", "profiles")
    providers_raw = _section(sources, "providers.yaml", "providers")
    removed_roles = sorted(set(live.roles.roles) - set(roles_raw))
    removed_pools = set(live.pools.pools) - set(pools_raw)
    removed_profiles = set(live.profiles.profiles) - set(profiles_raw)

    problems: list[tuple[str, list[str]]] = []
    for role in removed_roles:
        if role in held:
            problems.append((f"role '{role}' is held and would be removed", held[role]))
    for role, holders in sorted(held.items()):
        live_role = live.roles.roles.get(role)
        if live_role is None:
            continue
        if live_role.pool in removed_pools:
            problems.append((f"pool '{live_role.pool}' is removed while held role '{role}' uses it", holders))
            continue
        for member in live.pools.pools.get(live_role.pool, []):
            if member in removed_profiles:
                problems.append((f"profile '{member}' is removed while held role '{role}' uses it", holders))
    problems.extend(_agent_problems(agents, roles_raw, pools_raw, profiles_raw, providers_raw))
    return problems


def _section(sources: Mapping[str, Mapping[str, Any] | None], file: str, key: str) -> Mapping[str, Any]:
    raw = sources.get(file)
    if not isinstance(raw, Mapping):
        return {}
    section = raw.get(key)
    return section if isinstance(section, Mapping) else {}


def _owner_only_fields(live: ProjectConfig, candidate: ProjectConfig) -> list[str]:
    """Owner-only changes, compared on effective parsed values (R-P6a-5)."""
    fields: list[str] = []
    if live.providers.model_dump() != candidate.providers.model_dump():
        fields.append("providers.yaml")
    if live.routing.review_rules.model_dump() != candidate.routing.review_rules.model_dump():
        fields.append("routing.yaml review_rules")
    for name, role in sorted(candidate.roles.roles.items()):
        old = live.roles.roles.get(name)
        old_approval = old.approval if old is not None else "workspace"
        old_orchestrator = old.orchestrator_may_manage if old is not None else False
        if role.approval != old_approval:
            fields.append(f"roles.{name}.approval")
        if role.orchestrator_may_manage != old_orchestrator:
            fields.append(f"roles.{name}.orchestrator_may_manage")
    return fields


def _diff_summary(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    """One line per changed entry: file, top-level key and sub-key where the value is a mapping."""
    lines: list[str] = []
    for name in YAML_FILES:
        before, after = old["files"][name], new["files"][name]
        if before == after:
            continue
        for key in sorted(set(before) | set(after)):
            old_value, new_value = before.get(key), after.get(key)
            if old_value == new_value:
                continue
            if isinstance(old_value, dict) and isinstance(new_value, dict):
                for sub in sorted(set(old_value) | set(new_value)):
                    if old_value.get(sub) != new_value.get(sub):
                        lines.append(f"{name} {key}.{sub}: {_change_word(old_value, new_value, sub)}")
            else:
                lines.append(f"{name} {key}: changed")
    for card in sorted(set(old["cards"]) | set(new["cards"])):
        if old["cards"].get(card) != new["cards"].get(card):
            lines.append(f"{card}: {_change_word(old['cards'], new['cards'], card)}")
    return lines


def _change_word(old: Mapping[str, Any], new: Mapping[str, Any], key: str) -> str:
    if key not in old:
        return "added"
    if key not in new:
        return "removed"
    return "changed"


def _merge(
    live_body: Mapping[str, Any], changes: Mapping[str, str | None]
) -> tuple[dict[str, Any], dict[str, str], list[ConfigIssue]]:
    """Apply a files map to the live body: YAML text replaces a file, a null deletes a card only."""
    issues: list[ConfigIssue] = []
    sources: dict[str, Any] = {name: live_body["files"][name] for name in YAML_FILES}
    cards: dict[str, str] = dict(live_body["cards"])
    for path, text in changes.items():
        if path in YAML_FILES:
            if text is None:
                issues.append(ConfigIssue(path, "file", "a required catalog file cannot be deleted"))
            elif not isinstance(text, str):
                issues.append(ConfigIssue(path, "file", "file content must be YAML text"))
            else:
                parsed = parse_yaml_text(path, text, issues)
                if parsed is not None:
                    sources[path] = parsed
        elif path.startswith(_CARDS):
            if text is None:
                if path in cards:
                    del cards[path]
                else:
                    issues.append(ConfigIssue(path, "cards", "there is no such card to delete"))
            elif not isinstance(text, str):
                issues.append(ConfigIssue(path, "cards", "card content must be text"))
            else:
                cards[path] = text
        else:
            issues.append(
                ConfigIssue(
                    path, "file", "not a catalog file; use one of the eight YAML files or cards/<name>"
                )
            )
    return sources, cards, issues


class _OwnerOnlyChange(Exception):
    """Internal: a non-owner apply touched owner-only fields. Rolls back the apply transaction."""

    def __init__(self, fields: list[str], summary: list[str]) -> None:
        super().__init__(", ".join(fields))
        self.fields = fields
        self.summary = summary


class CatalogService:
    """Read, validate, apply and export the catalog."""

    def __init__(self, store: Store, clock: Clock, ids: IdFactory, provider: CatalogProvider) -> None:
        self._store = store
        self._clock = clock
        self._ids = ids
        self._provider = provider
        self._writer = Writer(clock, ids)

    @property
    def provider(self) -> CatalogProvider:
        """The live-catalog provider this service reads through."""
        return self._provider

    def get(self, actor: str, file: str | None = None) -> dict[str, Any]:
        """``catalog_get``: the live version, its hash and the files as deterministic text."""
        with self._store.read() as rx:
            authorize(load_actor(rx, actor), Operation.CATALOG_READ)
        live = self._provider.current()
        files: dict[str, str] = dict(render_yaml_files(live.body))
        files.update(live.body["cards"])
        if file is not None:
            if file not in files:
                raise NotFound("catalog file", file)
            files = {file: files[file]}
        return {"version": live.version, "sha256": live.sha256, "files": dict(sorted(files.items()))}

    def validate(self, actor: str, files: Mapping[str, str | None]) -> dict[str, Any]:
        """``catalog_validate``: located errors, owner-only fields and a diff summary. Writes nothing."""
        with self._store.read() as rx:
            acting = load_actor(rx, actor)
            authorize(acting, Operation.CATALOG_VALIDATE)
            held = _held_roles(rx)
            agents = _live_agents(rx)
        live = self._provider.current()
        sources, cards, issues = _merge(live.body, _checked_files(files))
        errors = [_issue_dict(i) for i in issues]
        in_use = [] if issues else _in_use_problems(held, live.config, sources, agents)
        summary: list[str] = []
        owner_only: list[str] = []
        changed = False
        if not issues and not in_use:
            try:
                candidate = build_catalog(sources, cards)
            except ConfigError as exc:
                errors = [_issue_dict(i) for i in exc.issues]
            else:
                new_body = to_body(candidate)
                changed = canonical_json(new_body) != canonical_json(live.body)
                summary = _diff_summary(live.body, new_body)
                owner_only = _owner_only_fields(live.config, candidate)
        return {
            "valid": not errors and not in_use,
            "errors": errors,
            "in_use": [{"reason": reason, "holders": holders} for reason, holders in in_use],
            "changed": changed,
            "owner_only": owner_only,
            "summary": _truncate(summary),
        }

    def apply(
        self,
        actor: str,
        files: Mapping[str, str | None],
        expected_sha256: str,
        note: str,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """``catalog_apply``: validate, then insert the next version in one transaction."""
        require_text(idempotency_key, "idempotency_key")
        require_text(expected_sha256, "expected_sha256")
        if not isinstance(note, str):
            raise DomainValidationError("note must be a string")
        if not files:
            raise DomainValidationError("files must name at least one file")
        checked = _checked_files(files)
        request = {"files": dict(sorted(checked.items())), "expected_sha256": expected_sha256, "note": note}
        try:
            with self._store.write() as tx:
                acting = load_actor(tx, actor)
                authorize(acting, Operation.CATALOG_APPLY)
                return run_idempotent(
                    tx,
                    self._clock,
                    actor,
                    _OP_APPLY,
                    idempotency_key,
                    request,
                    lambda t: self._apply_in(t, acting, checked, expected_sha256, note),
                )
        except _OwnerOnlyChange as pending:
            escalation_id = self._raise_owner_escalation(actor, pending.fields, pending.summary, note)
            raise OwnerApprovalRequired(pending.fields, escalation_id) from None

    def _apply_in(
        self,
        tx: Tx,
        acting: Actor,
        changes: Mapping[str, str | None],
        expected_sha256: str,
        note: str,
    ) -> dict[str, Any]:
        live = _read_latest(tx)
        if live is None:
            raise NotFound("catalog", "live")
        if expected_sha256 != live.sha256:
            raise CatalogVersionConflict(expected_sha256, live.version, live.sha256)
        sources, cards, issues = _merge(live.body, changes)
        held = _held_roles(tx)
        if not issues:
            problems = _in_use_problems(held, live.config, sources, _live_agents(tx))
            if problems:
                reason, holders = problems[0]
                raise CatalogInUse(reason, holders)
            try:
                candidate = build_catalog(sources, cards)
            except ConfigError as exc:
                issues = exc.issues
        if issues:
            raise CatalogInvalid(issues)
        new_body = to_body(candidate)
        if canonical_json(new_body) == canonical_json(live.body):
            return {"changed": False, "version": live.version, "sha256": live.sha256}
        if candidate.project.name != live.config.project.name:
            raise DomainValidationError("project name is immutable once the catalog is live")
        owner_only = _owner_only_fields(live.config, candidate)
        if owner_only and acting.kind != "owner":
            raise _OwnerOnlyChange(owner_only, _diff_summary(live.body, new_body))

        version = live.version + 1
        sha = body_sha256(new_body)
        now = self._writer.now()
        tx.execute(
            "INSERT INTO catalog_versions (version, sha256, body, applied_by, note, at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (version, sha, canonical_json(new_body), acting.node_id, note, now),
        )
        tx.execute("UPDATE projects SET config_hash = ? WHERE name = ?", (sha, candidate.project.name))
        self._writer.events.emit(
            tx,
            ENTITY_CATALOG,
            str(version),
            ev.CATALOG_APPLIED,
            acting.ref,
            {
                "version": version,
                "sha256": sha,
                "note": note,
                "summary": _truncate(_diff_summary(live.body, new_body)),
            },
        )
        return {"changed": True, "version": version, "sha256": sha}

    def _raise_owner_escalation(self, actor: str, fields: list[str], summary: list[str], note: str) -> str:
        """Record the owner's catalog_change escalation in its own transaction.

        It has no task; it is delivered to the owner node's inbox (R-P6a-2).
        """
        question = "\n".join(
            _truncate(
                [
                    f"Catalog change needs owner approval: {', '.join(fields)}.",
                    *summary,
                    f"Proposer note: {note}",
                ]
            )
        )
        with self._store.write() as tx:
            escalation = create_escalation(
                tx,
                self._writer,
                now=self._writer.now(),
                actor=actor,
                task_id=None,
                raised_by=actor,
                audience="owner",
                cause="catalog_change",
                question=question,
                options=[],
                recommendation=None,
                source_message_id=None,
                notify=True,
            )
        return escalation.id

    def export_files(self) -> dict[str, str]:
        """Every live file as deterministic text (YAML and cards), for ``thub catalog export``."""
        live = self._provider.current()
        files: dict[str, str] = dict(render_yaml_files(live.body))
        files.update(live.body["cards"])
        return dict(sorted(files.items()))


def _checked_files(files: Mapping[str, str | None]) -> dict[str, str | None]:
    if not isinstance(files, Mapping):
        raise DomainValidationError("files must be a map from path to text")
    for path in files:
        if not isinstance(path, str):
            raise DomainValidationError("file paths must be strings")
    size = sum(len(text.encode("utf-8")) for text in files.values() if isinstance(text, str))
    if size > CATALOG_SIZE_LIMIT:
        raise CatalogTooLarge(size, CATALOG_SIZE_LIMIT)
    return dict(files)


def _issue_dict(issue: ConfigIssue) -> dict[str, str]:
    return {"file": issue.file, "location": issue.location, "message": issue.message}


def _truncate(lines: list[str]) -> list[str]:
    """Keep a summary within the owner-only limit (lines past the limit are dropped)."""
    kept: list[str] = []
    size = 0
    for line in lines:
        size += len(line.encode("utf-8")) + 1
        if size > OWNER_ONLY_SUMMARY_LIMIT:
            kept.append("...")
            break
        kept.append(line)
    return kept


def read_catalog_name(project_dir: Path) -> str | None:
    """The project name in a catalog directory, if its project.yaml names one."""
    sources, _cards = read_catalog_dir(project_dir)
    project = sources.get("project.yaml")
    if project is None or not isinstance(project.get("name"), str):
        return None
    return str(project["name"])


def ensure_catalog(store: Store, clock: Clock, ids: IdFactory, config: ProjectConfig) -> bool:
    """Import ``config`` as version 1 when no catalog version exists (R-P6a-7). True when it did.

    This is the one bootstrap path: ``serve --project-dir`` and ``thub catalog import`` on an empty
    hub both reach it through ``bootstrap_catalog``, and ``create_app`` reaches it for a
    configuration handed in directly.
    """
    writer = Writer(clock, ids)
    body = to_body(config)
    sha = body_sha256(body)
    project = config.project
    with store.write() as tx:
        if tx.fetchone("SELECT 1 FROM catalog_versions LIMIT 1") is not None:
            return False
        owner = tx.fetchone("SELECT id FROM nodes WHERE kind = 'owner' ORDER BY created_at, id LIMIT 1")
        if owner is None:
            raise DomainValidationError("the hub has no owner node; run 'thub init' first")
        now = writer.now()
        row = tx.fetchone("SELECT id FROM projects WHERE name = ?", (project.name,))
        if row is None:
            root = normalise_path(project.repo_path) if project.repo_path else None
            if root is not None and tx.fetchone("SELECT 1 FROM projects WHERE root = ?", (root,)) is not None:
                root = None
            tx.execute(
                "INSERT INTO projects (id, name, repo_path, root, base_branch, config_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ids.new(), project.name, project.repo_path, root, project.base_branch, sha, now),
            )
        else:
            tx.execute("UPDATE projects SET config_hash = ? WHERE id = ?", (sha, row["id"]))
        tx.execute(
            "INSERT INTO catalog_versions (version, sha256, body, applied_by, note, at) "
            "VALUES (1, ?, ?, ?, 'bootstrap', ?)",
            (sha, canonical_json(body), owner["id"], now),
        )
        writer.events.emit(
            tx,
            ENTITY_CATALOG,
            "1",
            ev.CATALOG_APPLIED,
            owner["id"],
            {"version": 1, "sha256": sha, "note": "bootstrap", "summary": []},
        )
    return True


def bootstrap_catalog(store: Store, clock: Clock, ids: IdFactory, project_dir: Path) -> bool:
    """``serve --project-dir``: import the directory when the hub has no catalog yet.

    Later starts ignore the directory. A different project name is logged and changes nothing.
    """
    if store_has_catalog(store):
        stored = _stored_project_name(store)
        found = read_catalog_name(project_dir)
        if found is not None and stored is not None and found != stored:
            _log.warning(
                "catalog directory names project %r but the hub holds %r; the directory is ignored",
                found,
                stored,
            )
        return False
    sources, cards = read_catalog_dir(project_dir)
    config = build_catalog(sources, cards)
    return ensure_catalog(store, clock, ids, config)


def store_has_catalog(store: Store) -> bool:
    """True once at least one catalog version has been stored."""
    with store.read() as rx:
        return rx.fetchone("SELECT 1 FROM catalog_versions LIMIT 1") is not None


def _stored_project_name(store: Store) -> str | None:
    with store.read() as rx:
        live = _read_latest(rx)
    return None if live is None else live.config.project.name
