"""P6f: the hub loads its claim key at startup and refuses a damaged key file."""

import pytest

from tests.api.conftest import ApiEnv, api_env
from trishul_agent_hub.app import create_app
from trishul_agent_hub.auth.claim_key import CLAIM_KEY_FILENAME
from trishul_agent_hub.errors import ClaimKeyError

__all__ = ["api_env"]


def test_startup_creates_key_and_refuses_wrong_length(api_env: ApiEnv) -> None:
    path = api_env.settings.data_dir / CLAIM_KEY_FILENAME
    key = path.read_bytes()
    assert len(key) == 32
    create_app(api_env.settings, api_env.config, store=api_env.store, clock=api_env.clock, ids=api_env.ids)
    assert path.read_bytes() == key
    path.write_bytes(key[:16])
    with pytest.raises(ClaimKeyError):
        create_app(
            api_env.settings, api_env.config, store=api_env.store, clock=api_env.clock, ids=api_env.ids
        )
    assert path.read_bytes() == key[:16]
