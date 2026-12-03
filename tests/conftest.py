"""Common fixtures for the portainer tests."""

from collections.abc import AsyncGenerator, Generator
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from pyportainer import PortainerEventListener
from pyportainer.models.docker import (
    DockerContainer,
    DockerContainerStats,
    DockerSystemDF,
    DockerVolume,
    LocalImageInformation,
    PortainerImageUpdateStatus,
)
from pyportainer.models.docker_inspect import DockerInfo, DockerInspect, DockerVersion
from pyportainer.models.image_pull import DockerImagePullEvent
from pyportainer.models.portainer import (
    Endpoint,
    PortainerSystemStatus,
    PortainerSystemVersion,
)
from pyportainer.models.stacks import Stack
from pyportainer.watcher import PortainerImageWatcherResult
import pytest
from syrupy.assertion import SnapshotAssertion

from custom_components.portainer_plus.const import DOMAIN
from homeassistant.const import CONF_API_TOKEN, CONF_URL, CONF_VERIFY_SSL

from pytest_homeassistant_custom_component.syrupy import HomeAssistantSnapshotExtension
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    load_json_array_fixture,
    load_json_value_fixture,
)

MOCK_TEST_CONFIG = {
    CONF_URL: "https://127.0.0.1:9000/",
    CONF_API_TOKEN: "test_api_token",
    CONF_VERIFY_SSL: True,
}

TEST_ENTRY = "portainer_test_entry_123"
TEST_INSTANCE_ID = "299ab403-70a8-4c05-92f7-bf7a994d50df"
TEST_CONTAINER_NAME = "practical_morse"
TEST_CONTAINER_ID = "ee20facfb3b3ed4cd362c1e88fc89a53908ad05fb3a4103bca3f9b28292d14bf"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable loading the custom integration in all tests."""


@pytest.fixture
def snapshot(snapshot: SnapshotAssertion) -> SnapshotAssertion:
    """Use the Home Assistant snapshot format."""
    return snapshot.use_extension(HomeAssistantSnapshotExtension)


@pytest.fixture
def entity_registry_enabled_by_default() -> Generator[None]:
    """Enable all entities, including ones disabled by default."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        return_value=True,
        new_callable=PropertyMock,
    ):
        yield


@pytest.fixture
def mock_setup_entry() -> Generator[AsyncMock]:
    """Override async_setup_entry."""
    with patch(
        "custom_components.portainer_plus.async_setup_entry", return_value=True
    ) as mock_setup_entry:
        yield mock_setup_entry


@pytest.fixture
def mock_portainer_watcher() -> Generator[MagicMock]:
    """Mock PortainerImageWatcher with no results by default."""
    with patch(
        "custom_components.portainer_plus.PortainerImageWatcher", autospec=True
    ) as mock_watcher_class:
        watcher = mock_watcher_class.return_value
        watcher.last_check = None
        watcher.results = {
            (
                1,
                "aa86eacfb3b3ed4cd362c1e88fc89a53908ad05fb3a4103bca3f9b28292d14bf",
            ): PortainerImageWatcherResult(
                endpoint_id=1,
                container_id="aa86eacfb3b3ed4cd362c1e88fc89a53908ad05fb3a4103bca3f9b28292d14bf",
                status=PortainerImageUpdateStatus(
                    update_available=True,
                    local_digest="sha256:c0537ff6a5218ef531ece93d4984efc99bbf3f7497c0a7726c88e2bb7584dc96",
                    registry_digest="sha256:newdigest123456789",
                ),
            )
        }
        yield watcher


@pytest.fixture
def mock_portainer_client(mock_portainer_watcher: MagicMock) -> Generator[AsyncMock]:
    """Mock Portainer client with dynamic exception injection support."""
    with (
        patch(
            "custom_components.portainer_plus.Portainer", autospec=True
        ) as mock_client,
        patch(
            "custom_components.portainer_plus.config_flow.Portainer",
            new=mock_client,
        ),
    ):
        client = mock_client.return_value

        client.get_endpoints.return_value = [
            Endpoint.from_dict(endpoint)
            for endpoint in load_json_array_fixture("endpoints.json")
        ]
        client.get_containers.return_value = [
            DockerContainer.from_dict(container)
            for container in load_json_array_fixture("containers.json")
        ]
        client.docker_info.return_value = DockerInfo.from_dict(
            load_json_value_fixture("docker_info.json")
        )
        client.docker_version.return_value = DockerVersion.from_dict(
            load_json_value_fixture("docker_version.json")
        )
        client.container_stats.return_value = DockerContainerStats.from_dict(
            load_json_value_fixture("container_stats.json")
        )
        client.docker_system_df.return_value = DockerSystemDF.from_dict(
            load_json_value_fixture("docker_system_df.json")
        )
        client.inspect_container.return_value = DockerInspect.from_dict(
            load_json_value_fixture("container_inspect.json")
        )
        client.get_image.return_value = LocalImageInformation.from_dict(
            load_json_value_fixture("local_image_information.json")
        )

        client.restart_container = AsyncMock(return_value=None)
        client.images_prune = AsyncMock(return_value=None)
        client.container_recreate = AsyncMock(return_value=None)
        pull_events = [
            DockerImagePullEvent.from_dict(event)
            for event in load_json_array_fixture("image_pull.json")
        ]

        async def _image_pull(
            endpoint_id: int, image: str
        ) -> AsyncGenerator[DockerImagePullEvent]:
            for event in pull_events:
                yield event

        client.image_pull = MagicMock(side_effect=_image_pull)
        client.get_stacks.return_value = [
            Stack.from_dict(stack)
            for stack in load_json_array_fixture("stacks.json")
        ]
        client.portainer_system_status.return_value = PortainerSystemStatus.from_dict(
            load_json_value_fixture("portainer_system_status.json")
        )
        client.portainer_system_version.return_value = PortainerSystemVersion.from_dict(
            load_json_value_fixture("portainer_system_version.json")
        )
        client.get_volumes.return_value = [
            DockerVolume.from_dict(volume)
            for volume in load_json_array_fixture("volumes.json")
        ]

        client.restart_container = AsyncMock(return_value=None)
        client.images_prune = AsyncMock(return_value=None)
        client.start_container = AsyncMock(return_value=None)
        client.stop_container = AsyncMock(return_value=None)
        client.start_stack = AsyncMock(return_value=None)
        client.stop_stack = AsyncMock(return_value=None)
        client.container_recreate = AsyncMock(return_value=None)

        yield client


@pytest.fixture(autouse=True)
def enable_all_entities(entity_registry_enabled_by_default: None) -> None:
    """Enable all entities when they are registered."""


@pytest.fixture(autouse=True)
def mock_portainer_event_listeners() -> Generator[dict[int, MagicMock]]:
    """Mock PortainerEventListener; one MagicMock instance per endpoint_id.

    Autouse because the real listener reconnects in a tight loop when its
    event stream ends immediately, as the mocked client's does.
    """
    instances: dict[int, MagicMock] = {}

    def _factory(
        portainer: MagicMock, endpoint_id: int | None = None, **kwargs
    ) -> MagicMock:
        instance = MagicMock(spec=PortainerEventListener)
        instances[endpoint_id] = instance
        return instance

    with patch(
        "custom_components.portainer_plus.coordinator.PortainerEventListener",
        side_effect=_factory,
    ):
        yield instances


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    """Mock a config entry."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Portainer test",
        data=MOCK_TEST_CONFIG,
        unique_id=TEST_INSTANCE_ID,
        entry_id=TEST_ENTRY,
        version=5,
        options={"add_volumes": True},
    )
