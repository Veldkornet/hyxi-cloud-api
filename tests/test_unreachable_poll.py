"""poll_devices() when HYXI can't be reached while the token is still valid."""

import logging
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from hyxi_cloud_api import api as api_module
from hyxi_cloud_api.api import HyxiApiClient

# The aiohttp the client uses: other test modules put a stand-in in sys.modules.
aiohttp = api_module.aiohttp


def _answer(payload: dict | None = None):
    """A request context manager answering with this payload."""
    response = MagicMock(status=200)
    response.json = AsyncMock(
        return_value=payload or {"success": True, "data": [], "code": "0"}
    )
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    return context


def _failure(error: Exception):
    """A request context manager that fails to get an answer."""
    context = MagicMock()
    context.__aenter__ = AsyncMock(side_effect=error)
    context.__aexit__ = AsyncMock(return_value=False)
    return context


def _client(get, post=None) -> HyxiApiClient:
    """A client with a valid token and one discovered inverter in one plant."""
    session = MagicMock()
    session.get = MagicMock(side_effect=get)
    session.post = MagicMock(side_effect=post or get)
    client = HyxiApiClient("ak", "sk", "https://api.com", session)
    client.token = "Bearer token"
    client.token_expires_at = time.time() + 3600
    client._discovery_cache = {
        "plants": [{"plantId": "P1"}],
        "device_info": {
            "10600000000001": {"model": "Inverter", "device_type_code": "INVERTER"}
        },
    }
    return client


@pytest.mark.parametrize(
    "error",
    [aiohttp.ClientConnectionError("no route"), TimeoutError()],
    ids=["no-connection", "timeout"],
)
@pytest.mark.asyncio
async def test_poll_raises_when_nothing_answers(caplog, error):
    """An outage raises instead of returning devices without readings, and
    logs nothing above DEBUG."""
    caplog.set_level(logging.DEBUG, logger="hyxi_cloud_api.api")
    client = _client(lambda *_args, **_kwargs: _failure(error))

    with pytest.raises(aiohttp.ClientConnectionError) as raised:
        await client.poll_devices()

    assert raised.value.__cause__ is error
    assert all(record.levelno == logging.DEBUG for record in caplog.records)


@pytest.mark.asyncio
async def test_poll_keeps_results_when_some_requests_answer(caplog):
    """One endpoint failing to answer is not an outage, and is logged."""
    client = _client(
        lambda *_args, **_kwargs: _failure(TimeoutError()),
        post=lambda *_args, **_kwargs: _answer(),
    )

    results = await client.poll_devices()

    assert list(results) == ["10600000000001"]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors
    assert all(isinstance(r.exc_info[1], TimeoutError) for r in errors)


@pytest.mark.asyncio
async def test_poll_counts_an_error_answer_as_reachable():
    """A cloud that answers with a rejection is reachable, even when other
    requests get no answer."""
    client = _client(
        lambda *_args, **_kwargs: _failure(TimeoutError()),
        post=lambda *_args, **_kwargs: _answer({"success": False, "code": "X1"}),
    )

    assert await client.poll_devices()


@pytest.mark.asyncio
async def test_poll_recovers_after_an_outage():
    """Each poll is judged on its own requests."""
    down = {"value": True}

    def request(*_args, **_kwargs):
        return _failure(TimeoutError()) if down["value"] else _answer()

    client = _client(request)
    with pytest.raises(aiohttp.ClientConnectionError):
        await client.poll_devices()

    down["value"] = False
    assert await client.poll_devices()


@pytest.mark.asyncio
async def test_poll_with_no_devices_does_not_raise():
    """With nothing discovered there is nothing to request."""
    client = _client(lambda *_args, **_kwargs: _failure(TimeoutError()))
    client._discovery_cache = {}

    assert await client.poll_devices() == {}


@pytest.mark.asyncio
async def test_fetch_outside_a_poll_still_logs_a_timeout(caplog):
    """Only poll_devices() raises for an outage, so elsewhere the failure is
    logged as it happens."""
    client = _client(lambda *_args, **_kwargs: _failure(TimeoutError()))

    await client._fetch_device_metrics("10600000000001", {"metrics": {}})

    assert [r.levelno for r in caplog.records] == [logging.ERROR]
