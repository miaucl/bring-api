"""Tests for registering a Home Assistant installation for push."""

from datetime import UTC, datetime
from http import HTTPStatus
import logging

from aioresponses import aioresponses
import pytest

from bring_api import (
    Bring,
    BringAuthException,
    BringParseException,
    BringPushConfigResponse,
    BringRequestException,
)

from .conftest import DEFAULT_HEADERS, UUID, load_fixture

INSTALLATION_ID = "11111111-1111-4111-8111-111111111111"
URL = (
    f"https://api.getbring.com/rest/v2/bringusers/{UUID}"
    f"/homeassistant/installations/{INSTALLATION_ID}"
)


async def test_register_push_installation(
    bring: Bring,
    mocked: aioresponses,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test registering returns the MQTT settings without logging the token."""
    await bring.login()
    mocked.put(
        URL, status=HTTPStatus.OK, body=load_fixture("push_config_response.json")
    )
    caplog.set_level(logging.DEBUG)

    config = await bring.register_push_installation(INSTALLATION_ID)

    assert config == BringPushConfigResponse(
        enabled=True,
        endpoint="prefix-ats.iot.us-east-1.amazonaws.com",
        authorizerName="bring-homeassistant-authorizer",
        clientId=f"ha-{INSTALLATION_ID}",
        topicFilter=f"bring/users/{UUID}/#",
        token="MQTT_TOKEN",
        expiresAt=datetime(2026, 11, 28, 12, 0, 0, 123456, tzinfo=UTC),
    )
    mocked.assert_called_with(URL, method="PUT", headers=DEFAULT_HEADERS)
    assert "MQTT_TOKEN" not in caplog.text


async def test_register_push_installation_disabled(
    bring: Bring, mocked: aioresponses
) -> None:
    """Test registering while push is disabled for the user."""
    await bring.login()
    mocked.put(
        URL,
        status=HTTPStatus.OK,
        body=load_fixture("push_config_disabled_response.json"),
    )

    assert await bring.register_push_installation(
        INSTALLATION_ID
    ) == BringPushConfigResponse(enabled=False)


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        '{"enabled": true, "endpoint": "endpoint"}',
        '{"enabled": true, "endpoint": "e", "authorizerName": "a", "clientId": "c", '
        '"topicFilter": "t", "token": "t", "expiresAt": "tomorrow"}',
    ],
)
async def test_register_push_installation_parse_exception(
    bring: Bring, mocked: aioresponses, body: str
) -> None:
    """Test invalid or incomplete settings raise a parse exception."""
    await bring.login()
    mocked.put(URL, status=HTTPStatus.OK, body=body)

    with pytest.raises(BringParseException):
        await bring.register_push_installation(INSTALLATION_ID)


@pytest.mark.parametrize(
    ("status", "exception"),
    [
        (HTTPStatus.BAD_REQUEST, BringRequestException),
        (HTTPStatus.FORBIDDEN, BringRequestException),
        (HTTPStatus.UNAUTHORIZED, BringAuthException),
    ],
)
async def test_register_push_installation_request_exception(
    bring: Bring,
    mocked: aioresponses,
    status: HTTPStatus,
    exception: type[Exception],
) -> None:
    """Test request exceptions."""
    await bring.login()
    mocked.put(URL, status=status, body="", repeat=True)

    with pytest.raises(exception):
        await bring.register_push_installation(INSTALLATION_ID)


async def test_unregister_push_installation(bring: Bring, mocked: aioresponses) -> None:
    """Test unregistering an installation."""
    await bring.login()
    mocked.delete(URL, status=HTTPStatus.NO_CONTENT)

    await bring.unregister_push_installation(INSTALLATION_ID)

    mocked.assert_called_with(URL, method="DELETE", headers=DEFAULT_HEADERS)


async def test_unregister_push_installation_request_exception(
    bring: Bring, mocked: aioresponses
) -> None:
    """Test request exceptions when unregistering."""
    await bring.login()
    mocked.delete(URL, status=HTTPStatus.FORBIDDEN)

    with pytest.raises(BringRequestException):
        await bring.unregister_push_installation(INSTALLATION_ID)
