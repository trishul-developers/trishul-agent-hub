"""Loader and cross-file validator for the catalog (catalog v2, PLAN_V2 section 4).

One build path serves both sources of a catalog: YAML files on disk (``load_project``) and
the parsed files of a replacement or a stored body (``build_catalog``). Validation always
runs on the whole catalog, so an apply is checked as a unit.
"""

from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from pydantic import ValidationError

from trishul_agent_hub.config.catalog import body_sha256, to_body
from trishul_agent_hub.config.schemas import (
    CATALOG_VERSION,
    YAML_FILES,
    GatesFile,
    PoolsFile,
    ProfileFile,
    ProjectConfig,
    ProjectFile,
    ProvidersFile,
    ResourcesFile,
    RolesFile,
    RoutingFile,
)
from trishul_agent_hub.errors import ConfigError, ConfigIssue

_SCHEMAS: dict[str, type[Any]] = {
    "project.yaml": ProjectFile,
    "providers.yaml": ProvidersFile,
    "pools.yaml": PoolsFile,
    "profiles.yaml": ProfileFile,
    "roles.yaml": RolesFile,
    "routing.yaml": RoutingFile,
    "gates.yaml": GatesFile,
    "resources.yaml": ResourcesFile,
}

CONVERT_HINT = "run 'thub catalog convert <dir>' to convert it"


def parse_yaml_text(filename: str, text: str, issues: list[ConfigIssue]) -> dict[str, Any] | None:
    """Parse one YAML document; a non-mapping or a syntax error is recorded as an issue."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        issues.append(ConfigIssue(file=filename, location="syntax", message=f"YAML syntax error: {exc}"))
        return None
    if not isinstance(data, dict):
        issues.append(
            ConfigIssue(file=filename, location="root", message="Top-level content must be a YAML mapping")
        )
        return None
    return data


def _load_yaml_file(file_path: Path, filename: str, issues: list[ConfigIssue]) -> dict[str, Any] | None:
    try:
        text = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        issues.append(ConfigIssue(file=filename, location="io", message=f"Failed to read file: {exc}"))
        return None
    return parse_yaml_text(filename, text, issues)


def read_catalog_dir(
    project_dir: Path, required: tuple[str, ...] = YAML_FILES
) -> tuple[dict[str, dict[str, Any] | None], dict[str, str]]:
    """Read the YAML files and the ``cards/`` directory of a catalog directory.

    Only ``required`` files are read (the converter reads a version 1 directory, which has no
    ``pools.yaml``). An absent file is reported as ``None`` and left to ``build_catalog``, so a
    version 1 directory gets the convert hint together with its missing-file issues.
    """
    issues: list[ConfigIssue] = []
    sources: dict[str, dict[str, Any] | None] = {name: None for name in YAML_FILES}
    for name in required:
        if (project_dir / name).is_file():
            sources[name] = _load_yaml_file(project_dir / name, name, issues)
    cards: dict[str, str] = {}
    cards_dir = project_dir / "cards"
    if cards_dir.is_dir():
        for card in sorted(cards_dir.iterdir()):
            if card.is_file():
                try:
                    cards[f"cards/{card.name}"] = card.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    issues.append(
                        ConfigIssue(
                            file=f"cards/{card.name}", location="io", message=f"Failed to read: {exc}"
                        )
                    )
    if issues:
        raise ConfigError(issues)
    return sources, cards


def build_catalog(
    sources: Mapping[str, Mapping[str, Any] | None],
    cards: Mapping[str, str],
) -> ProjectConfig:
    """Validate the parsed eight files and the cards as one catalog.

    ``sources`` maps each YAML file name to its parsed mapping (``None`` when absent).
    Raises ``ConfigError`` listing every issue found, file by file, before cross-validation.
    """
    issues: list[ConfigIssue] = []
    project_raw = sources.get("project.yaml")
    if project_raw is not None and "catalog_version" not in project_raw:
        issues.append(
            ConfigIssue(
                file="project.yaml",
                location="catalog_version",
                message=f"catalog version 1 is not supported; {CONVERT_HINT}",
            )
        )
    for card_key, problem in _cards_issues(cards):
        issues.append(ConfigIssue(file=card_key, location="cards", message=problem))

    objects: dict[str, Any] = {}
    for name in YAML_FILES:
        raw = sources.get(name)
        if raw is None:
            issues.append(
                ConfigIssue(file=name, location="file", message=f"Configuration file '{name}' is missing")
            )
            continue
        objects[name] = _validate_schema(_SCHEMAS[name], raw, name, issues)
    if issues or any(objects.get(name) is None for name in YAML_FILES):
        raise ConfigError(issues)
    if objects["project.yaml"].catalog_version != CATALOG_VERSION:
        raise ConfigError([ConfigIssue("project.yaml", "catalog_version", "must be 2")])

    config = ProjectConfig(
        project=objects["project.yaml"],
        providers=objects["providers.yaml"],
        pools=objects["pools.yaml"],
        profiles=objects["profiles.yaml"],
        roles=objects["roles.yaml"],
        gates=objects["gates.yaml"],
        resources=objects["resources.yaml"],
        routing=objects["routing.yaml"],
        cards=dict(cards),
    )
    _cross_validate(config, issues)
    if issues:
        raise ConfigError(issues)
    return config


def _cards_issues(cards: Mapping[str, str]) -> list[tuple[str, str]]:
    problems: list[tuple[str, str]] = []
    for key in cards:
        parts = PurePosixPath(key).parts
        if len(parts) != 2 or parts[0] != "cards" or parts[1] in ("", ".", "..") or "\\" in key:
            problems.append((key, "card files must be named cards/<name>"))
    return problems


def _validate_schema(
    schema_cls: type[Any],
    data: Mapping[str, Any],
    filename: str,
    issues: list[ConfigIssue],
) -> Any | None:
    try:
        return schema_cls.model_validate(dict(data))
    except ValidationError as exc:
        for err in exc.errors():
            loc_str = ".".join(str(p) for p in err["loc"]) or "root"
            issues.append(ConfigIssue(file=filename, location=loc_str, message=err["msg"]))
        return None


def _is_absolute(path: str) -> bool:
    norm = path.replace("\\", "/")
    return norm.startswith("/") or norm[1:2] == ":"


def _cross_validate(config: ProjectConfig, issues: list[ConfigIssue]) -> None:
    """Cross-file rules: references resolve, card paths stay in cards/, review roles are not full."""
    profiles = config.profiles.profiles
    providers = config.providers.providers

    # Pools name profiles; each profile names a provider, a model on it, and a supported effort.
    for pool_name, members in config.pools.pools.items():
        if not members:
            issues.append(
                ConfigIssue("pools.yaml", f"pools.{pool_name}", "A pool must list at least one profile")
            )
        for idx, member in enumerate(members):
            if member not in profiles:
                issues.append(
                    ConfigIssue(
                        "pools.yaml",
                        f"pools.{pool_name}[{idx}]",
                        f"Profile '{member}' is not defined in profiles.yaml",
                    )
                )

    for prof_name, target in profiles.items():
        loc = f"profiles.{prof_name}"
        if target.provider not in providers:
            issues.append(
                ConfigIssue(
                    "profiles.yaml", f"{loc}.provider", f"Provider '{target.provider}' is not defined"
                )
            )
            continue
        model = providers[target.provider].models.get(target.model)
        if model is None:
            issues.append(
                ConfigIssue(
                    "profiles.yaml",
                    f"{loc}.model",
                    f"Model '{target.model}' is not defined for provider '{target.provider}'",
                )
            )
            continue
        if target.effort not in model.efforts:
            allowed = [e.value for e in model.efforts]
            issues.append(
                ConfigIssue(
                    "profiles.yaml",
                    f"{loc}.effort",
                    f"Effort '{target.effort.value}' not supported for model '{target.model}' "
                    f"(allowed: {allowed})",
                )
            )

    for role_name, role in config.roles.roles.items():
        loc = f"roles.{role_name}"
        if role.pool not in config.pools.pools:
            issues.append(ConfigIssue("roles.yaml", f"{loc}.pool", f"Pool '{role.pool}' is not defined"))
        _check_card(config, role_name, role.card, issues)
        if "review" in role.task_kinds and role.approval == "full":
            issues.append(
                ConfigIssue(
                    "roles.yaml",
                    f"{loc}.approval",
                    "a role that includes task kind 'review' may not have approval 'full'",
                )
            )
        for lease in role.leases:
            if lease not in config.resources.resources:
                issues.append(
                    ConfigIssue("roles.yaml", f"{loc}.leases", f"Lease resource '{lease}' is not defined")
                )
        for field_name, patterns in (("paths_allow", role.paths_allow), ("paths_deny", role.paths_deny)):
            for pattern in patterns:
                problem = _glob_problem(pattern)
                if problem is not None:
                    issues.append(ConfigIssue("roles.yaml", f"{loc}.{field_name}", problem))

    _cross_validate_resources(config, issues)
    _cross_validate_routing(config, issues)


def _check_card(config: ProjectConfig, role_name: str, card: str, issues: list[ConfigIssue]) -> None:
    loc = f"roles.{role_name}.card"
    norm = card.replace("\\", "/")
    parts = PurePosixPath(norm).parts
    if not card.strip() or _is_absolute(card) or ".." in parts or len(parts) != 2 or parts[0] != "cards":
        issues.append(ConfigIssue("roles.yaml", loc, f"Card path '{card}' must be a file inside cards/"))
        return
    if card not in config.cards:
        issues.append(ConfigIssue("roles.yaml", loc, f"Card file '{card}' is not in the catalog"))


def _glob_problem(pattern: str) -> str | None:
    if not pattern or not pattern.strip():
        return "Empty glob string is not allowed"
    norm = pattern.replace("\\", "/")
    if _is_absolute(pattern):
        return f"Absolute glob path '{pattern}' is not allowed"
    if ".." in PurePosixPath(norm).parts:
        return f"Glob pattern '{pattern}' must not contain '..' segments"
    return None


def _cross_validate_resources(config: ProjectConfig, issues: list[ConfigIssue]) -> None:
    resources = config.resources.resources
    for res_name, res_cfg in resources.items():
        for excluded in res_cfg.excludes:
            if excluded not in resources:
                issues.append(
                    ConfigIssue(
                        "resources.yaml",
                        f"resources.{res_name}.excludes",
                        f"Excluded resource '{excluded}' is not defined",
                    )
                )
            elif res_name not in resources[excluded].excludes:
                issues.append(
                    ConfigIssue(
                        "resources.yaml",
                        f"resources.{res_name}.excludes",
                        f"Resource exclusion is not symmetric: '{res_name}' excludes '{excluded}' only",
                    )
                )


def _cross_validate_routing(config: ProjectConfig, issues: list[ConfigIssue]) -> None:
    defined_tiers = {tier_def.tier.value for tier_def in config.project.risk_tiers}
    defined_gate_sets = set(config.gates.gates.keys())
    defined_providers = set(config.providers.providers.keys())

    for kind_name, routing_cfg in config.routing.task_kinds.items():
        loc = f"task_kinds.{kind_name}"
        for tier in routing_cfg.portable:
            if tier not in defined_tiers:
                issues.append(
                    ConfigIssue("routing.yaml", f"{loc}.portable.{tier}", f"Tier '{tier}' is not defined")
                )
        for tier, prov_list in routing_cfg.never_to.items():
            if tier not in defined_tiers:
                issues.append(
                    ConfigIssue("routing.yaml", f"{loc}.never_to.{tier}", f"Tier '{tier}' is not defined")
                )
            for p in prov_list:
                if p not in defined_providers:
                    issues.append(
                        ConfigIssue(
                            "routing.yaml",
                            f"{loc}.never_to.{tier}",
                            f"Provider '{p}' in never_to is not defined in providers.yaml",
                        )
                    )
        for tier, gs_name in routing_cfg.gate_set.items():
            if tier not in defined_tiers:
                issues.append(
                    ConfigIssue("routing.yaml", f"{loc}.gate_set.{tier}", f"Tier '{tier}' is not defined")
                )
            if gs_name not in defined_gate_sets:
                issues.append(
                    ConfigIssue(
                        "routing.yaml",
                        f"{loc}.gate_set.{tier}",
                        f"Gate set '{gs_name}' is not defined in gates.yaml",
                    )
                )

    for tier in config.routing.review_rules.cross_provider_required:
        if tier not in defined_tiers:
            issues.append(
                ConfigIssue(
                    "routing.yaml",
                    "review_rules.cross_provider_required",
                    f"Tier '{tier}' is not defined in project.yaml risk_tiers",
                )
            )


def load_project(path: Path | str) -> ProjectConfig:
    """Load and validate the catalog in a directory (the eight YAML files and ``cards/``)."""
    sources, cards = read_catalog_dir(Path(path).resolve())
    return build_catalog(sources, cards)


def compute_config_hash(config: ProjectConfig) -> str:
    """SHA-256 of the canonical catalog body (the value ``catalog_versions.sha256`` stores)."""
    return body_sha256(to_body(config))
