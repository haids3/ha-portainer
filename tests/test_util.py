"""Tests for the Portainer utility functions."""

from aiohttp import ClientResponseError, ClientSession, web
from pyportainer import Portainer
from pyportainer.exceptions import PortainerConnectionError
import pytest

from custom_components.portainer_plus.util import (
    async_raise_for_status,
    error_reason,
    with_tag,
)
from pytest_aiohttp import AiohttpServer


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        pytest.param(
            {
                "json": {
                    "message": "Error recreating container",
                    "details": "conflicting options: hostname and the network mode",
                }
            },
            "Error recreating container: "
            "conflicting options: hostname and the network mode",
            id="portainer",
        ),
        pytest.param(
            {"json": {"message": "no such image"}}, "no such image", id="docker"
        ),
        pytest.param({"json": {}}, "Internal Server Error", id="empty"),
        pytest.param({"text": "<html>"}, "Internal Server Error", id="not_json"),
        pytest.param({"json": ["error"]}, "Internal Server Error", id="not_an_error"),
    ],
)
@pytest.mark.usefixtures("socket_enabled")
async def test_error_reason(
    aiohttp_server: AiohttpServer, response: dict, reason: str
) -> None:
    """Test the reason of a failed request is kept through pyportainer."""

    async def _handler(request: web.Request) -> web.Response:
        if "json" in response:
            return web.json_response(response["json"], status=500)
        return web.Response(text=response["text"], status=500)

    app = web.Application()
    app.router.add_get("/api/endpoints", _handler)
    server = await aiohttp_server(app)

    async with ClientSession(raise_for_status=async_raise_for_status) as session:
        portainer = Portainer(
            str(server.make_url("/")), "token", session=session, max_retries=0
        )
        with pytest.raises(PortainerConnectionError) as err:
            await portainer.get_endpoints()

    assert isinstance(err.value.__cause__, ClientResponseError)
    assert error_reason(err.value) == reason


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("rogerfar/rdtclient", "rogerfar/rdtclient:latest"),
        ("ubuntu", "ubuntu:latest"),
        ("localhost:5000/demo", "localhost:5000/demo:latest"),
        ("localhost:5000/demo:v1", "localhost:5000/demo:v1"),
        ("ghcr.io/immich-app/immich-server:release",) * 2,
        ("valkey/valkey@sha256:a137a2b60aca",) * 2,
        ("valkey/valkey:8@sha256:a137a2b60aca",) * 2,
    ],
)
def test_with_tag(image: str, expected: str) -> None:
    """Test only names without a tag or digest get one."""
    assert with_tag(image) == expected
