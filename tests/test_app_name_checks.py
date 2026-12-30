import pytest

from trishul_agent_hub.auth.app_credentials import check_app_name
from trishul_agent_hub.errors import DomainValidationError


@pytest.mark.parametrize("name", ["a", "0", "my-app", "a" * 40, "app-"])
def test_valid_app_names(name: str) -> None:
    assert check_app_name(name) == name


@pytest.mark.parametrize("name", ["", "App", "my app", "my/app", "my\\app", "a" * 41, "-app"])
def test_invalid_app_names(name: str) -> None:
    with pytest.raises(DomainValidationError):
        check_app_name(name)


@pytest.mark.parametrize("name", ["my-app\n", "my-app\r\n", "my-app "])
def test_a_trailing_newline_is_not_a_valid_app_name(name: str) -> None:
    with pytest.raises(DomainValidationError):
        check_app_name(name)
