"""Tests for the Portainer button platform."""

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

from pyportainer.exceptions import (
    PortainerAuthenticationError,
    PortainerConnectionError,
    PortainerTimeoutError,
)
from pyportainer.models.stacks import Stack, StackType
import pytest
from syrupy.assertion import SnapshotAssertion

from homeassistant.components.button import SERVICE_PRESS
from custom_components.portainer_plus.const import DOMAIN
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from . import setup_integration

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    load_json_array_fixture,
    snapshot_platform,
)

BUTTON_DOMAIN = "button"
UPDATE_STACK_ENTITY_ID = "button.webstack_update_stack"


async def test_all_button_entities_snapshot(
    hass: HomeAssistant,
    snapshot: SnapshotAssertion,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Snapshot test for all Portainer button entities."""
    with patch(
        "custom_components.portainer_plus._PLATFORMS",
        [Platform.BUTTON],
    ):
        await setup_integration(hass, mock_config_entry)
        await snapshot_platform(
            hass, entity_registry, snapshot, mock_config_entry.entry_id
        )


@pytest.mark.parametrize(
    ("action", "client_method"),
    [
        ("restart", "restart_container"),
    ],
)
async def test_buttons_containers(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    action: str,
    client_method: str,
) -> None:
    """Test pressing a Portainer container button triggers call."""
    await setup_integration(hass, mock_config_entry)

    entity_id = f"button.practical_morse_{action}_container"
    method_mock = getattr(mock_portainer_client, client_method)
    pre_calls = len(method_mock.mock_calls)

    await hass.services.async_call(
        BUTTON_DOMAIN,
        SERVICE_PRESS,
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
    )

    assert len(method_mock.mock_calls) == pre_calls + 1


async def test_button_recreate_pulls_image_by_name(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test recreate pulls the image the container was created from, not Portainer."""
    await setup_integration(hass, mock_config_entry)

    await hass.services.async_call(
        BUTTON_DOMAIN,
        SERVICE_PRESS,
        {ATTR_ENTITY_ID: "button.practical_morse_recreate_container"},
        blocking=True,
    )

    mock_portainer_client.image_pull.assert_called_once_with(1, "example-image:1.0")
    mock_portainer_client.container_recreate.assert_called_once()
    assert (
        mock_portainer_client.container_recreate.call_args.kwargs["pull_image"] is False
    )


@pytest.mark.parametrize(
    ("exception", "client_method"),
    [
        (PortainerAuthenticationError("auth"), "restart_container"),
        (PortainerConnectionError("conn"), "restart_container"),
        (PortainerTimeoutError("timeout"), "restart_container"),
    ],
)
async def test_buttons_containers_exceptions(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    exception: Exception,
    client_method: str,
) -> None:
    """Test that Portainer buttons, but this time when they will do boom for sure."""
    await setup_integration(hass, mock_config_entry)

    action = client_method.split("_", maxsplit=1)[0]
    entity_id = f"button.practical_morse_{action}_container"

    method_mock = getattr(mock_portainer_client, client_method)
    method_mock.side_effect = exception

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )


async def test_buttons_invalid_auth_starts_reauth(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test an invalid API key on press starts a reauth flow."""
    await setup_integration(hass, mock_config_entry)
    mock_portainer_client.restart_container.side_effect = PortainerAuthenticationError(
        "auth"
    )

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: "button.practical_morse_restart_container"},
            blocking=True,
        )
    await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress()
    assert len(flows) == 1
    assert flows[0]["context"]["source"] == SOURCE_REAUTH


@pytest.mark.parametrize(
    ("entity_id", "client_method", "arguments", "options"),
    [
        (
            "button.my_environment_prune_unused_images",
            "images_prune",
            (),
            {"endpoint_id": 1, "dangling": False, "until": timedelta(0)},
        ),
        (
            "button.my_environment_prune_unused_volumes",
            "prune_volumes",
            (1,),
            {},
        ),
        (
            "button.my_environment_prune_build_cache",
            "prune_build_cache",
            (1,),
            {"all_cache": True},
        ),
    ],
)
async def test_buttons_endpoint(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    entity_id: str,
    client_method: str,
    arguments: tuple[int, ...],
    options: dict[str, Any],
) -> None:
    """Test pressing a Portainer endpoint button triggers call."""
    await setup_integration(hass, mock_config_entry)

    await hass.services.async_call(
        BUTTON_DOMAIN,
        SERVICE_PRESS,
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
    )

    getattr(mock_portainer_client, client_method).assert_called_once_with(
        *arguments, **options
    )


@pytest.mark.parametrize(
    ("entity_id", "client_method"),
    [
        ("button.my_environment_prune_unused_images", "images_prune"),
        ("button.my_environment_prune_unused_volumes", "prune_volumes"),
        ("button.my_environment_prune_build_cache", "prune_build_cache"),
    ],
)
async def test_prune_does_not_hold_up_other_buttons(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    entity_id: str,
    client_method: str,
) -> None:
    """Test other buttons work while a prune is running."""
    await setup_integration(hass, mock_config_entry)
    prune_started = asyncio.Event()
    finish_prune = asyncio.Event()

    async def _prune(*args: Any, **kwargs: Any) -> None:
        prune_started.set()
        await finish_prune.wait()

    getattr(mock_portainer_client, client_method).side_effect = _prune
    prune = hass.async_create_task(
        hass.services.async_call(
            BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: entity_id}, blocking=True
        )
    )
    try:
        async with asyncio.timeout(5):
            await prune_started.wait()
            await hass.services.async_call(
                BUTTON_DOMAIN,
                SERVICE_PRESS,
                {ATTR_ENTITY_ID: "button.practical_morse_restart_container"},
                blocking=True,
            )
        mock_portainer_client.restart_container.assert_called_once()
        assert not prune.done()
    finally:
        finish_prune.set()
        await prune


@pytest.mark.parametrize(
    ("exception", "entity_suffix", "client_method"),
    [
        (PortainerAuthenticationError("auth"), "prune_unused_images", "images_prune"),
        (PortainerConnectionError("conn"), "prune_unused_images", "images_prune"),
        (PortainerTimeoutError("timeout"), "prune_unused_images", "images_prune"),
        (PortainerTimeoutError("timeout"), "prune_build_cache", "prune_build_cache"),
    ],
)
async def test_buttons_endpoints_exceptions(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    exception: Exception,
    entity_suffix: str,
    client_method: str,
) -> None:
    """Test that Portainer buttons, but this time when they will do boom for sure."""
    await setup_integration(hass, mock_config_entry)

    method_mock = getattr(mock_portainer_client, client_method)
    method_mock.side_effect = exception

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: f"button.my_environment_{entity_suffix}"},
            blocking=True,
        )


async def test_button_update_stack(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test pressing the update stack button redeploys the stack."""
    await setup_integration(hass, mock_config_entry)

    await hass.services.async_call(
        BUTTON_DOMAIN,
        SERVICE_PRESS,
        {ATTR_ENTITY_ID: UPDATE_STACK_ENTITY_ID},
        blocking=True,
    )

    mock_portainer_client.update_stack.assert_called_once_with(
        1, 1, timeout=timedelta(minutes=10)
    )


@pytest.mark.parametrize(
    ("exception", "translation_key"),
    [
        (PortainerAuthenticationError("auth"), "invalid_auth"),
        (PortainerConnectionError("conn"), "cannot_connect"),
        (PortainerTimeoutError("timeout"), "timeout_connect"),
    ],
)
async def test_button_update_stack_exceptions(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
    exception: Exception,
    translation_key: str,
) -> None:
    """Test the update stack button raises a translated error when the update fails."""
    await setup_integration(hass, mock_config_entry)
    mock_portainer_client.update_stack.side_effect = exception

    with pytest.raises(HomeAssistantError) as exc_info:
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: UPDATE_STACK_ENTITY_ID},
            blocking=True,
        )
    assert exc_info.value.translation_key == translation_key


async def test_button_update_stack_not_for_kubernetes(
    hass: HomeAssistant,
    mock_portainer_client: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test Kubernetes stacks don't get an update button."""
    stacks = load_json_array_fixture("stacks.json")
    stacks[0]["Type"] = StackType.KUBERNETES
    mock_portainer_client.get_stacks.return_value = [
        Stack.from_dict(stack) for stack in stacks
    ]

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(UPDATE_STACK_ENTITY_ID) is None
    assert hass.states.get("button.dashy_update_stack") is not None
