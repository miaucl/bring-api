"""Tests for native shopping-list item labels."""

from http import HTTPStatus

from aioresponses import aioresponses
import pytest
from yarl import URL

from bring_api import Bring, BringItemLabel, BringRequestException

from .conftest import UUID

ITEM_UUID = "00000000-0000-0000-0000-000000000001"
LIST_URL = f"https://api.getbring.com/rest/v2/bringlists/{UUID}"
ITEMS_URL = f"{LIST_URL}/items"


def list_response(flags: dict[str, bool] | None) -> dict:
    """Return a list with one open item."""
    return {
        "uuid": UUID,
        "status": "REGISTERED",
        "items": {
            "purchase": [
                {
                    "uuid": ITEM_UUID,
                    "itemId": "Paprika",
                    "specification": "2 Packungen",
                    "attributes": [{"type": "PURCHASE_CONDITIONS", "content": flags}]
                    if flags is not None
                    else [],
                }
            ],
            "recently": [],
        },
    }


@pytest.mark.parametrize("label", list(BringItemLabel))
async def test_set_item_label(
    bring: Bring, mocked: aioresponses, label: BringItemLabel
) -> None:
    """Send an attribute-only change and preserve the other conditions."""
    await bring.login()
    mocked.clear()
    before = {key.value: key != label for key in BringItemLabel}
    after = dict.fromkeys(before, True)
    mocked.get(LIST_URL, payload=list_response(before))
    mocked.put(ITEMS_URL, status=HTTPStatus.OK)
    mocked.get(LIST_URL, payload=list_response(after))

    await bring.set_item_label(UUID, ITEM_UUID, label, True, sender="test")

    (request,) = mocked.requests[("PUT", URL(ITEMS_URL))]
    change = request.kwargs["json"]["changes"][0]
    assert request.kwargs["json"]["sender"] == "test"
    assert change["uuid"] == ITEM_UUID
    assert change["operation"] == "ATTRIBUTE_UPDATE"
    assert change["attribute"] == {"type": "PURCHASE_CONDITIONS", "content": after}
    assert isinstance(change["timestamp"], float)
    assert "spec" not in change


async def test_clear_label_when_attribute_disappears(
    bring: Bring, mocked: aioresponses
) -> None:
    """Accept an empty attributes array after the final label is cleared."""
    await bring.login()
    mocked.clear()
    mocked.get(LIST_URL, payload=list_response({"discounted": True}))
    mocked.put(ITEMS_URL, status=HTTPStatus.OK)
    mocked.get(LIST_URL, payload=list_response(None))

    await bring.set_item_label(UUID, ITEM_UUID, BringItemLabel.DISCOUNTED, False)

    (request,) = mocked.requests[("PUT", URL(ITEMS_URL))]
    assert request.kwargs["json"]["changes"][0]["attribute"]["content"] == {
        "urgent": False,
        "convenient": False,
        "discounted": False,
    }


async def test_missing_item_is_not_updated(bring: Bring, mocked: aioresponses) -> None:
    """Reject an unknown item UUID without sending a write."""
    await bring.login()
    mocked.clear()
    mocked.get(LIST_URL, payload=list_response(None))

    with pytest.raises(
        BringRequestException, match="Open shopping list item not found"
    ):
        await bring.set_item_label(UUID, UUID, BringItemLabel.URGENT, True)

    assert ("PUT", URL(ITEMS_URL)) not in mocked.requests


async def test_unpersisted_label_is_an_error(
    bring: Bring, mocked: aioresponses
) -> None:
    """Reject an accepted write when it does not persist the requested label."""
    await bring.login()
    mocked.clear()
    mocked.get(LIST_URL, payload=list_response(None))
    mocked.put(ITEMS_URL, status=HTTPStatus.OK)
    mocked.get(LIST_URL, payload=list_response(None))

    with pytest.raises(BringRequestException, match="Could not verify"):
        await bring.set_item_label(UUID, ITEM_UUID, BringItemLabel.URGENT, True)
