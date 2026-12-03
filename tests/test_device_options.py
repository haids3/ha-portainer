"""Test the Portainer Plus device options and stale device removal."""

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

from freezegun.api import FrozenDateTimeFactory
from pyportainer.models.docker import DockerContainer
import pytest

from custom_components.portainer_plus.const import (
    CONF_ADD_CONTAINERS,
    CONF_ADD_STACKS,
    CONF_ADD_VOLUMES,
    CONF_REMOVE_STALE_DEVICES,
    CONF_STALE_DEVICE_GRACE,
    DOMAIN,
)
from custom_components.portainer_plus.coordinator import DEFAULT_SCAN_INTERVAL
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .conftest import TEST_ENTRY

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    load_json_array_fixture,
)

ALL_ENABLED = {
    CONF_ADD_CONTAINERS: True,
    CONF_ADD_STACKS: True,
    CONF_ADD_VOLUMES: True,
    CONF_REMOVE_STALE_DEVICES: True,
    CONF_STALE_DEVICE_GRACE: 10,
}
CONTAINER_IDENTIFIER = (DOMAIN, f"{TEST_ENTRY}_1_focused_einstein")
STACK_IDENTIFIER = (DOMAIN, f"{TEST_ENTRY}_1_stack_1")
VOLUME_IDENTIFIER = (DOMAIN, f"{TEST_ENTRY}_1_volume_myvolume")
ENDPOINT_IDENTIFIER = (DOMAIN, f"{TEST_ENTRY}_1")


def _models(device_registry: dr.DeviceRegistry) -> set[str | None]:
    return {
        device.model
        for device in dr.async_entries_for_config_entry(device_registry, TEST_ENTRY)
    }


def _containers_without(name: str) -> list[DockerContainer]:
    return [
        DockerContainer.from_dict(container)
        for container in load_json_array_fixture("containers.json")
        if f"/{name}" not in container["Names"]
    ]


async def _setup(
    hass: HomeAssistant, entry: MockConfigEntry, options: dict[str, Any]
) -> None:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options=options)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta):
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize(
    ("options", "missing_model"),
    [
        pytest.param(ALL_ENABLED | {CONF_ADD_VOLUMES: False}, "Volume", id="volumes"),
        pytest.param(
            ALL_ENABLED | {CONF_ADD_CONTAINERS: False}, "Container", id="containers"
        ),
        pytest.param(ALL_ENABLED | {CONF_ADD_STACKS: False}, "Stack", id="stacks"),
    ],
)
async def test_disabled_type_not_added(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    options: dict[str, Any],
    missing_model: str,
) -> None:
    """Test a disabled resource type gets no devices."""
    await _setup(hass, mock_config_entry, options)

    models = _models(device_registry)
    assert missing_model not in models
    assert {"Endpoint", "Container", "Stack", "Volume"} - {missing_model} <= models


async def test_volumes_disabled_skips_volume_requests(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test volume data is not fetched when volumes are disabled."""
    await _setup(hass, mock_config_entry, ALL_ENABLED | {CONF_ADD_VOLUMES: False})

    mock_portainer_client.get_volumes.assert_not_called()


async def test_stacks_disabled_nests_containers_under_endpoint(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """Test containers of a stack sit under the endpoint when stacks are disabled."""
    await _setup(hass, mock_config_entry, ALL_ENABLED | {CONF_ADD_STACKS: False})

    endpoint = device_registry.async_get_device_by_identifier(
        ENDPOINT_IDENTIFIER, TEST_ENTRY
    )
    container = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{TEST_ENTRY}_1_serene_banach"), TEST_ENTRY
    )
    assert endpoint is not None
    assert container is not None
    assert container.via_device_id == endpoint.id


async def test_disabling_type_removes_existing_devices(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Test turning a type off removes its devices and entities on reload."""
    await _setup(hass, mock_config_entry, ALL_ENABLED)
    volume = device_registry.async_get_device_by_identifier(
        VOLUME_IDENTIFIER, TEST_ENTRY
    )
    assert volume is not None
    assert er.async_entries_for_device(entity_registry, volume.id)

    hass.config_entries.async_update_entry(
        mock_config_entry, options=ALL_ENABLED | {CONF_ADD_VOLUMES: False}
    )
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert (
        device_registry.async_get_device_by_identifier(VOLUME_IDENTIFIER, TEST_ENTRY)
        is None
    )
    assert not er.async_entries_for_device(entity_registry, volume.id)
    assert device_registry.async_get_device_by_identifier(
        CONTAINER_IDENTIFIER, TEST_ENTRY
    )


async def test_stale_container_removed_after_grace(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a removed container keeps its device until the grace period ends."""
    await _setup(hass, mock_config_entry, ALL_ENABLED)
    device = device_registry.async_get_device_by_identifier(
        CONTAINER_IDENTIFIER, TEST_ENTRY
    )
    assert device is not None

    mock_portainer_client.get_containers.return_value = _containers_without(
        "focused_einstein"
    )
    await _tick(hass, freezer, DEFAULT_SCAN_INTERVAL)
    assert device_registry.async_get_device_by_identifier(
        CONTAINER_IDENTIFIER, TEST_ENTRY
    )

    await _tick(hass, freezer, timedelta(minutes=10))
    assert (
        device_registry.async_get_device_by_identifier(CONTAINER_IDENTIFIER, TEST_ENTRY)
        is None
    )
    assert not er.async_entries_for_device(entity_registry, device.id)

    # A container that comes back afterwards is added again
    mock_portainer_client.get_containers.return_value = _containers_without("none")
    await _tick(hass, freezer, DEFAULT_SCAN_INTERVAL)
    device = device_registry.async_get_device_by_identifier(
        CONTAINER_IDENTIFIER, TEST_ENTRY
    )
    assert device is not None
    assert er.async_entries_for_device(entity_registry, device.id)


async def test_recreated_container_keeps_device(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a container that returns within the grace period keeps its device."""
    await _setup(hass, mock_config_entry, ALL_ENABLED)
    device = device_registry.async_get_device_by_identifier(
        CONTAINER_IDENTIFIER, TEST_ENTRY
    )
    assert device is not None
    entities = er.async_entries_for_device(entity_registry, device.id)

    mock_portainer_client.get_containers.return_value = _containers_without(
        "focused_einstein"
    )
    await _tick(hass, freezer, DEFAULT_SCAN_INTERVAL)
    mock_portainer_client.get_containers.return_value = _containers_without("none")
    await _tick(hass, freezer, timedelta(minutes=10))

    assert device_registry.async_get_device_by_identifier(
        CONTAINER_IDENTIFIER, TEST_ENTRY
    ) == (device_registry.async_get(device.id))
    assert er.async_entries_for_device(entity_registry, device.id) == entities
    assert "does not generate unique IDs" not in caplog.text


async def test_offline_endpoint_keeps_devices(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test devices of an offline endpoint are kept."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options=ALL_ENABLED | {CONF_STALE_DEVICE_GRACE: 0}
    )
    offline_device = device_registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, f"{TEST_ENTRY}_42_some_container")},
        model="Container",
    )
    gone_device = device_registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, f"{TEST_ENTRY}_1_gone_container")},
        model="Container",
    )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert device_registry.async_get(offline_device.id) is not None
    assert device_registry.async_get(gone_device.id) is None


async def test_stale_removal_disabled_keeps_devices(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test missing resources keep their devices when stale removal is off."""
    await _setup(
        hass,
        mock_config_entry,
        ALL_ENABLED | {CONF_REMOVE_STALE_DEVICES: False, CONF_ADD_VOLUMES: True},
    )
    device = device_registry.async_get_device_by_identifier(
        CONTAINER_IDENTIFIER, TEST_ENTRY
    )
    assert device is not None

    mock_portainer_client.get_containers.return_value = _containers_without(
        "focused_einstein"
    )
    await _tick(hass, freezer, DEFAULT_SCAN_INTERVAL)
    await _tick(hass, freezer, timedelta(hours=2))

    assert device_registry.async_get(device.id) is not None
    entities = er.async_entries_for_device(entity_registry, device.id)
    assert entities
    assert all(
        hass.states.get(entity.entity_id) is None
        or hass.states.get(entity.entity_id).state == STATE_UNAVAILABLE
        for entity in entities
    )


async def test_stale_removal_disabled_still_removes_disabled_types(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """Test turning a type off removes its devices even without stale removal."""
    await _setup(hass, mock_config_entry, ALL_ENABLED)
    assert device_registry.async_get_device_by_identifier(VOLUME_IDENTIFIER, TEST_ENTRY)

    hass.config_entries.async_update_entry(
        mock_config_entry,
        options=ALL_ENABLED
        | {CONF_ADD_VOLUMES: False, CONF_REMOVE_STALE_DEVICES: False},
    )
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert (
        device_registry.async_get_device_by_identifier(VOLUME_IDENTIFIER, TEST_ENTRY)
        is None
    )
