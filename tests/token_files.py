"""Read the token files `thub init` writes under the isolated test home."""

from pathlib import Path

from trishul_agent_hub.platform import default_home


def tokens_dir() -> Path:
    return default_home() / "tokens"


def read_bootstrap_tokens() -> dict[str, str]:
    """Identity to token for every token file in the test home."""
    return {
        path.name.removesuffix(".token"): path.read_text(encoding="utf-8").strip()
        for path in tokens_dir().glob("*.token")
    }
