"""Tests for the Portainer binary sensor platform."""

from typing import Any, cast
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
from pyportainer.exceptions import (
    PortainerAuthenticationError,
    PortainerConnectionError,
    PortainerNotFoundError,
    PortainerTimeoutError,
)
from pyportainer.models.docker import DockerContainer, EndpointStatus
from pyportainer.models.portainer import Endpoint
import pytest
from syrupy.assertion import SnapshotAssertion

from custom_components.portainer_plus.const import DOMAIN
from custom_components.portainer_plus.coordinator import DEFAULT_SCAN_INTERVAL
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import setup_integration
from .conftest import TEST_CONTAINER_ID

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    load_json_array_fixture,
    snapshot_platform,
)


@pytest.fixture(autouse=True)
def enable_all_entities(entity_registry_enabled_by_default: None) -> None:
    """Make sure all entities are enabled."""


async def test_all_entities(
    hass: HomeAssistant,
    snapshot: SnapshotAssertion,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Test all entities."""
    with patch(
        "custom_components.portainer_plus._PLATFORMS",
        [Platform.BINARY_SENSOR],
    ):
        await setup_integration(hass, mock_config_entry)
        await snapshot_platform(
            hass, entity_registry, snapshot, mock_config_entry.entry_id
        )


@pytest.mark.parametrize(
    ("exception"),
    [
        PortainerAuthenticationError("bad creds"),
        PortainerConnectionError("cannot connect"),
        PortainerTimeoutError("timeout"),
    ],
)
async def test_refresh_endpoints_exceptions(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    exception: Exception,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test entities go unavailable after endpoint refresh failures."""
    await setup_integration(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.LOADED

    mock_portainer_client.get_endpoints.side_effect = exception

    freezer.tick(DEFAULT_SCAN_INTERVAL)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (state := hass.states.get("binary_sensor.practical_morse_status"))
    assert state.state == STATE_UNAVAILABLE


@pytest.mark.parametrize(
    ("exception"),
    [
        PortainerAuthenticationError("bad creds"),
        PortainerConnectionError("cannot connect"),
        PortainerTimeoutError("timeout"),
    ],
)
async def test_refresh_containers_exceptions(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    exception: Exception,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test entities go unavailable after container refresh failures."""
    await setup_integration(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.LOADED

    mock_portainer_client.get_containers.side_effect = exception

    freezer.tick(DEFAULT_SCAN_INTERVAL)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (state := hass.states.get("binary_sensor.practical_morse_status"))
    assert state.state == STATE_UNAVAILABLE


async def test_endpoint_timeout_only_marks_that_endpoint_unavailable(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a timeout fetching one endpoint's data doesn't affect other endpoints."""
    endpoints = cast(
        list[dict[str, Any]],
        load_json_array_fixture("endpoints.json"),
    )
    for endpoint in endpoints:
        endpoint["Status"] = EndpointStatus.UP
    mock_portainer_client.get_endpoints.return_value = [
        Endpoint.from_dict(endpoint) for endpoint in endpoints
    ]

    await setup_integration(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert (state := hass.states.get("binary_sensor.my_edge_offline_status"))
    assert state.state != STATE_UNAVAILABLE

    docker_version = mock_portainer_client.docker_version.return_value

    async def _docker_version(endpoint_id: int) -> Any:
        if endpoint_id == 42:
            raise PortainerTimeoutError("timeout")
        return docker_version

    mock_portainer_client.docker_version.side_effect = _docker_version

    freezer.tick(DEFAULT_SCAN_INTERVAL)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert (state := hass.states.get("binary_sensor.my_edge_offline_status"))
    assert state.state == STATE_UNAVAILABLE
    assert (state := hass.states.get("binary_sensor.my_environment_status"))
    assert state.state != STATE_UNAVAILABLE


@pytest.mark.parametrize("gone", ["inspect_container", "container_stats"])
async def test_container_removed_during_refresh(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    gone: str,
) -> None:
    """Test a container removed right after it was listed doesn't fail the others."""
    await setup_integration(hass, mock_config_entry)

    request = getattr(mock_portainer_client, gone)
    answer = request.return_value

    async def _request(*args: Any, **kwargs: Any) -> Any:
        if TEST_CONTAINER_ID in (*args, *kwargs.values()):
            raise PortainerNotFoundError("no such container")
        return answer

    request.side_effect = _request
    freezer.tick(DEFAULT_SCAN_INTERVAL)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (state := hass.states.get("binary_sensor.funny_chatelet_status"))
    assert state.state == STATE_ON
    assert (state := hass.states.get("binary_sensor.practical_morse_status"))
    assert state.state == (
        STATE_UNAVAILABLE if gone == "inspect_container" else STATE_ON
    )


async def test_stopped_container_has_a_status(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test a container that is stopped when Home Assistant starts shows as off."""
    containers = cast(
        list[dict[str, Any]],
        load_json_array_fixture("containers.json"),
    )
    for container in containers:
        if "/practical_morse" in container["Names"]:
            container["State"] = "exited"
    mock_portainer_client.get_containers.return_value = [
        DockerContainer.from_dict(container) for container in containers
    ]

    await setup_integration(hass, mock_config_entry)

    assert (state := hass.states.get("binary_sensor.practical_morse_status"))
    assert state.state == STATE_OFF
