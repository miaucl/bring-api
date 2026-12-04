"""Tests for request method."""

import asyncio
from http import HTTPStatus
from unittest.mock import patch

import aiohttp
from aioresponses import aioresponses
import pytest
from yarl import URL

from bring_api import Bring, BringAuthException, BringRequestException

from .conftest import DEFAULT_HEADERS, UUID, load_fixture


@pytest.mark.parametrize(
    "exception",
    [
        asyncio.TimeoutError,
        aiohttp.ClientError,
    ],
)
async def test_request_exception(
    mocked: aioresponses,
    bring: Bring,
    exception: type[Exception],
) -> None:
    """Test request exceptions."""
    await bring.login()
    mocked.get(
        URL("https://api.getbring.com"),
        exception=exception,
    )

    with pytest.raises(BringRequestException):
        await bring._request("get", URL("https://api.getbring.com"))


async def test_auth_exception(
    mocked: aioresponses,
    bring: Bring,
) -> None:
    """Test request exceptions."""
    await bring.login()
    mocked.clear()
    mocked.post(
        "https://api.getbring.com/rest/v2/bringauth/token",
        status=HTTPStatus.UNAUTHORIZED,
        body=load_fixture("error_response.json"),
        repeat=True,
    )
    mocked.get(
        URL("https://api.getbring.com"),
        status=HTTPStatus.UNAUTHORIZED,
        body=load_fixture("error_response.json"),
        repeat=True,
    )

    with pytest.raises(BringAuthException):
        await bring._request("get", URL("https://api.getbring.com"))


async def test_auth_expired(
    mocked: aioresponses,
    bring: Bring,
) -> None:
    """Test refresh token before api request."""
    await bring.login()
    mocked.clear()
    bring._expires_at = 0

    mocked.post(
        "https://api.getbring.com/rest/v2/bringauth/token",
        status=HTTPStatus.OK,
        body=load_fixture("token_response.json"),
        repeat=True,
    )
    mocked.get(
        URL("https://api.getbring.com/test"),
        status=HTTPStatus.OK,
        repeat=True,
    )

    await bring._request("GET", URL("https://api.getbring.com/test"))

    mocked.assert_called_with(
        "https://api.getbring.com/test",
        method="get",
        headers=DEFAULT_HEADERS,
    )


async def test_bad_gateway_retry(mocked: aioresponses, bring: Bring) -> None:
    """Test retry logic for bad gateway errors."""

    await bring.login()
    mocked.clear()

    mocked.get(
        URL("https://api.getbring.com/test"),
        status=HTTPStatus.BAD_GATEWAY,
    )
    mocked.get(
        URL("https://api.getbring.com/test"),
        status=HTTPStatus.OK,
    )

    with patch("bring_api.bring.randint", return_value=0):
        await bring._request("GET", URL("https://api.getbring.com/test"))

    mocked.assert_called_with(
        "https://api.getbring.com/test",
        method="get",
        headers=DEFAULT_HEADERS,
    )

    assert len(mocked._responses) == 2


async def test_base_url(session: aiohttp.ClientSession, mocked: aioresponses) -> None:
    """Test requests go to an overridden base url."""
    bring = Bring(
        session,
        "EMAIL",
        "PASSWORD",
        base_url="https://bring.example/rest/",
    )
    bring.uuid = UUID
    mocked.get(
        f"https://bring.example/rest/bringusers/{UUID}/lists",
        status=HTTPStatus.OK,
        body=load_fixture("load_lists_response.json"),
    )

    assert (await bring.load_lists()).lists
