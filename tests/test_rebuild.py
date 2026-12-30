"""Tests for rebuilding containers that share the network of another container."""

import asyncio
from collections.abc import Callable, Generator
from copy import deepcopy
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientResponseError
from pyportainer import PortainerError
from pyportainer.exceptions import (
    PortainerAuthenticationError,
    PortainerConnectionError,
    PortainerImagePullError,
    PortainerNotFoundError,
)
from pyportainer.models.docker import DockerContainer
from pyportainer.models.docker_inspect import DockerInspect
import pytest

from custom_components.portainer_plus.const import DOMAIN
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceRegistry

from . import setup_integration
from .conftest import TEST_ENTRY

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    load_json_array_fixture,
    load_json_value_fixture,
)

# The container that the watcher found an update for
CONTAINER_NAME = "funny_chatelet"
CONTAINER_ID = "aa86eacfb3b3ed4cd362c1e88fc89a53908ad05fb3a4103bca3f9b28292d14bf"
ENTITY_ID = f"update.{CONTAINER_NAME}_image_update_available"
IMAGE = "example-image:1.0"
NETWORK_ID = "5a1dc0de"
NEW_ID = f"new:{CONTAINER_NAME}"
VOLUME = "9f28e2a3"
OLD_NAME = f"{CONTAINER_NAME}-old"
NEW_NAME = f"{CONTAINER_NAME}-new"


def docker_error(message: str, status: int = 400) -> PortainerError:
    """Return the error pyportainer raises when Docker refuses a request."""
    error_type = PortainerNotFoundError if status == 404 else PortainerConnectionError
    error = error_type(f"Connection error for POST https://127.0.0.1: {message}")
    error.__cause__ = ClientResponseError(
        MagicMock(), (), status=status, message=message
    )
    return error


def running_container(name: str, network_id: str | None = None) -> dict[str, Any]:
    """Return the details of a running container."""
    return {
        "Name": f"/{name}",
        "Image": f"sha256:{name}",
        "State": {
            "Running": True,
            "Restarting": False,
            "ExitCode": 0,
            "StartedAt": "before",
        },
        "Config": {
            "Hostname": "sidecar",
            "Domainname": "",
            "ExposedPorts": {"7878/tcp": {}},
            "Env": ["FOO=bar"],
            "Image": f"{name}:1.0",
            "Labels": {"com.docker.compose.project": "media"},
        },
        "HostConfig": {
            "Binds": ["/srv/config:/config"],
            "NetworkMode": f"container:{network_id}" if network_id else "media_default",
            "RestartPolicy": {"Name": "unless-stopped"},
        },
        "Mounts": [
            {
                "Type": "bind",
                "Source": "/srv/config",
                "Destination": "/config",
                "RW": True,
            }
        ],
    }


class FakeDocker:
    """The containers behind the Docker API that Portainer passes requests on to."""

    def __init__(self) -> None:
        """Start with the container to update, and the one whose network it uses."""
        self.containers: dict[str, dict[str, Any]] = {}
        self.add(NETWORK_ID, "sidecar")
        self.add(CONTAINER_ID, CONTAINER_NAME, NETWORK_ID)
        self.old["Config"]["Image"] = IMAGE
        self.images: dict[str, str] = {}
        # State of new containers once started, by name
        self.new_states: dict[str, dict[str, Any]] = {}
        # Errors by request, such as "sidecar stop" or "new:sidecar start"
        self.errors: dict[str, Exception] = {}
        self.requests: list[str] = []
        self.create_bodies: dict[str, dict[str, Any]] = {}
        self.on_request: Callable[[str], None] | None = None

    def add(self, container_id: str, name: str, network_id: str | None = None) -> None:
        """Add a running container."""
        self.containers[container_id] = {
            "Id": container_id,
            **running_container(name, network_id),
        }

    @property
    def old(self) -> dict[str, Any]:
        """Return the container to update, from before the update."""
        return self.containers[CONTAINER_ID]

    @property
    def create_body(self) -> dict[str, Any]:
        """Return what the updated container was created from."""
        return self.create_bodies[CONTAINER_NAME]

    def by_name(self, name: str) -> dict[str, Any]:
        """Return the container with a name."""
        return next(c for c in self.containers.values() if c["Name"] == f"/{name}")

    def names(self) -> set[str]:
        """Return the names of all containers."""
        return {container["Name"][1:] for container in self.containers.values()}

    def recreate(self, container_id: str, **state: Any) -> None:
        """Do what Portainer does to recreate a container."""
        container = self.containers.pop(container_id)
        container["Id"] = new_id = f"new:{container['Name'][1:]}"
        container["State"].update({"StartedAt": "after", **state})
        self.containers[new_id] = container

    async def request(
        self,
        uri: str,
        *,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Handle a request."""
        path = uri.removeprefix("endpoints/1/docker/")
        if path.startswith("images/"):
            name = path.removeprefix("images/").removesuffix("/json")
            if name not in self.images:
                raise docker_error(f"No such image: {name}", 404)
            return {"Id": self.images[name]}

        path = path.removeprefix("containers/")
        if path == "json":
            assert params == {"all": "1"}
            return [
                {
                    "Id": container["Id"],
                    "HostConfig": {
                        "NetworkMode": container["HostConfig"]["NetworkMode"]
                    },
                }
                for container in self.containers.values()
            ]
        container_id, _, action = path.partition("/")
        if path == "create":
            assert params is not None
            name = params["name"].removesuffix("-new")
            key = f"new:{name} create"
        else:
            action = action or "delete"
            container_id = next(
                (
                    container["Id"]
                    for container in self.containers.values()
                    if container["Name"] == f"/{container_id}"
                ),
                container_id,
            )
            key = f"{ {CONTAINER_ID: 'old'}.get(container_id, container_id)} {action}"
        if action != "json":
            self.requests.append(key)
        if self.on_request:
            self.on_request(key)
        await asyncio.sleep(0)
        if error := self.errors.get(key):
            raise error

        if path == "create":
            assert params is not None
            assert json_body is not None
            self.create_bodies[name] = json_body
            new_id = f"new:{name}"
            self.containers[new_id] = {
                "Id": new_id,
                "Name": f"/{params['name']}",
                # The name means whichever image has it when a container is created
                "Image": self.images.get(json_body["Image"]),
                "State": {"Running": False, "Restarting": False, "ExitCode": 0},
                "Config": json_body,
                "HostConfig": json_body["HostConfig"],
            }
            return {"Id": new_id, "Warnings": []}

        if (container := self.containers.get(container_id)) is None:
            raise docker_error(f"No such container: {container_id}", 404)
        match action:
            case "json":
                return deepcopy(container)
            case "stop":
                container["State"]["Running"] = False
            case "start":
                container["State"] = {
                    **container["State"],
                    "Running": True,
                    **self.new_states.get(container_id, {}),
                }
            case "rename":
                assert params is not None
                assert params["name"] not in self.names()
                container["Name"] = f"/{params['name']}"
            case "delete":
                assert method == "DELETE"
                del self.containers[container_id]
        return None

    async def tag(
        self, uri: str, *, method: str, params: dict[str, Any]
    ) -> tuple[MagicMock, MagicMock]:
        """Give a name to an image."""
        image_id = uri.removeprefix("endpoints/1/docker/images/").removesuffix("/tag")
        self.requests.append(f"{image_id} tag")
        if error := self.errors.get(f"{image_id} tag"):
            raise error
        self.images[f"{params['repo']}:{params['tag']}"] = image_id
        return MagicMock(), MagicMock()

    def assert_put_back(self) -> None:
        """Assert the old container is back and the new one is gone."""
        assert set(self.containers) == {NETWORK_ID, CONTAINER_ID}
        assert self.old["Name"] == f"/{CONTAINER_NAME}"
        assert self.old["State"]["Running"] is True


@pytest.fixture(autouse=True)
def start_check_delay() -> Generator[None]:
    """Do not wait for a new container to stay up."""
    with patch("custom_components.portainer_plus.rebuild.START_CHECK_DELAY", 0):
        yield


@pytest.fixture
def docker(mock_portainer_client: AsyncMock) -> FakeDocker:
    """Set up containers that share the network of another one."""
    fake_docker = FakeDocker()
    inspect = cast(dict[str, Any], load_json_value_fixture("container_inspect.json"))
    inspect["HostConfig"]["NetworkMode"] = f"container:{NETWORK_ID}"
    mock_portainer_client.inspect_container.return_value = DockerInspect.from_dict(
        inspect
    )
    mock_portainer_client._request = AsyncMock(side_effect=fake_docker.request)
    mock_portainer_client._open_stream = AsyncMock(side_effect=fake_docker.tag)
    return fake_docker


@pytest.fixture
async def integration(
    hass: HomeAssistant, docker: FakeDocker, mock_config_entry: MockConfigEntry
) -> MockConfigEntry:
    """Set up the integration."""
    with patch("custom_components.portainer_plus._PLATFORMS", [Platform.UPDATE]):
        await setup_integration(hass, mock_config_entry)
    return mock_config_entry


async def install(hass: HomeAssistant) -> None:
    """Install the image update."""
    await hass.services.async_call(
        "update", "install", {"entity_id": ENTITY_ID}, blocking=True
    )


@pytest.mark.usefixtures("integration")
async def test_rebuild(
    hass: HomeAssistant, docker: FakeDocker, mock_portainer_client: AsyncMock
) -> None:
    """Test the new container replaces the old one, without what Docker refuses."""
    await install(hass)

    mock_portainer_client.image_pull.assert_called_once_with(1, IMAGE)
    mock_portainer_client.container_recreate.assert_not_called()
    # The old container keeps running until Docker accepted the new one, and is only
    # removed once that has started
    assert docker.requests == [
        f"{NEW_ID} create",
        "old stop",
        "old rename",
        f"{NEW_ID} rename",
        f"{NEW_ID} start",
        "old delete",
    ]
    assert docker.create_body == {
        "Env": ["FOO=bar"],
        "Image": IMAGE,
        "Labels": {"com.docker.compose.project": "media"},
        "HostConfig": docker.create_body["HostConfig"],
    }
    assert docker.create_body["HostConfig"] == {
        "Binds": ["/srv/config:/config"],
        "NetworkMode": f"container:{NETWORK_ID}",
        "RestartPolicy": {"Name": "unless-stopped"},
    }
    assert docker.containers[NEW_ID]["Name"] == f"/{CONTAINER_NAME}"


@pytest.mark.usefixtures("integration")
async def test_rebuild_keeps_unnamed_volumes(
    hass: HomeAssistant, docker: FakeDocker
) -> None:
    """Test volumes Docker named itself are used again, instead of new, empty ones."""
    docker.old["HostConfig"]["Binds"] = ["library:/library/"]
    docker.old["HostConfig"]["Mounts"] = [
        {"Type": "volume", "Target": "/cache"},
        {"Type": "volume", "Source": "logs", "Target": "/logs"},
        {"Type": "bind", "Source": "/srv", "Target": "/srv"},
    ]
    docker.old["Mounts"] = [
        {"Type": "volume", "Name": name, "Destination": destination, "RW": rw}
        for name, destination, rw in (
            ("library", "/library", True),
            ("logs", "/logs", True),
            (VOLUME, "/cache", True),
            (f"{VOLUME}2", "/data", False),
        )
    ]

    await install(hass)

    host_config = docker.create_body["HostConfig"]
    assert host_config["Binds"] == [
        "library:/library/",
        f"{VOLUME}:/cache",
        f"{VOLUME}2:/data:ro",
    ]
    assert host_config["Mounts"] == [
        {"Type": "volume", "Source": "logs", "Target": "/logs"},
        {"Type": "bind", "Source": "/srv", "Target": "/srv"},
    ]


@pytest.mark.usefixtures("integration")
async def test_rebuild_refused_by_docker(
    hass: HomeAssistant, docker: FakeDocker
) -> None:
    """Test the old container isn't touched when the new one can't be created."""
    docker.errors[f"{NEW_ID} create"] = docker_error("conflicting options")

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_key == "request_failed"
    assert err.value.translation_placeholders == {"error": "conflicting options"}
    assert docker.requests == [f"{NEW_ID} create"]
    docker.assert_put_back()


@pytest.mark.parametrize(
    "failing_request", ["old stop", "old rename", f"{NEW_ID} rename", f"{NEW_ID} start"]
)
@pytest.mark.usefixtures("integration")
async def test_rebuild_failure_puts_old_container_back(
    hass: HomeAssistant, docker: FakeDocker, failing_request: str
) -> None:
    """Test the old container runs under its own name again when a step fails."""
    docker.errors[failing_request] = docker_error("no space left on device")

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_key == "rebuild_failed"
    assert err.value.translation_placeholders == {
        "container": CONTAINER_NAME,
        "error": "no space left on device",
    }
    docker.assert_put_back()


@pytest.mark.parametrize(
    "state",
    [
        {"Running": False, "Restarting": False, "ExitCode": 3},
        {"Running": True, "Restarting": True, "ExitCode": 3},
    ],
    ids=["exited", "restarting"],
)
@pytest.mark.usefixtures("integration")
async def test_rebuild_new_container_crashes(
    hass: HomeAssistant, docker: FakeDocker, state: dict[str, Any]
) -> None:
    """Test the old container is put back when the new one doesn't stay up."""
    docker.new_states[NEW_ID] = state

    with pytest.raises(HomeAssistantError, match="exit code 3") as err:
        await install(hass)

    assert err.value.translation_key == "rebuild_failed"
    docker.assert_put_back()


@pytest.mark.usefixtures("integration")
async def test_rebuild_failure_keeps_stopped_container_stopped(
    hass: HomeAssistant, docker: FakeDocker
) -> None:
    """Test a container that wasn't running isn't started when it is put back."""
    docker.old["State"]["Running"] = False
    docker.errors[f"{NEW_ID} start"] = docker_error("no space left on device")

    with pytest.raises(HomeAssistantError):
        await install(hass)

    assert docker.old["Name"] == f"/{CONTAINER_NAME}"
    assert docker.old["State"]["Running"] is False


@pytest.mark.usefixtures("integration")
async def test_rebuild_old_container_not_restored(
    hass: HomeAssistant, docker: FakeDocker
) -> None:
    """Test a failure to put the old container back is reported, and tries the rest."""
    docker.errors[f"{NEW_ID} start"] = docker_error("no space left on device")
    docker.errors[f"{NEW_ID} delete"] = docker_error("removal is in progress")

    def _fail_second_rename(key: str) -> None:
        # The new container has its final name by then, and can't be removed
        if key == f"{NEW_ID} start":
            docker.errors["old rename"] = docker_error("name already in use")

    docker.on_request = _fail_second_rename

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_key == "rebuild_not_restored"
    assert err.value.translation_placeholders == {
        "container": CONTAINER_NAME,
        "error": "no space left on device",
        "restore_error": "name already in use",
    }
    assert docker.old["Name"] == f"/{OLD_NAME}"
    assert docker.old["State"]["Running"] is True


@pytest.mark.usefixtures("integration")
async def test_rebuild_old_container_not_removed(
    hass: HomeAssistant, docker: FakeDocker, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the rebuild succeeds when only the old container can't be removed."""
    docker.errors["old delete"] = docker_error("removal is in progress")

    await install(hass)

    assert docker.containers[NEW_ID]["State"]["Running"] is True
    assert f"its old container {OLD_NAME} could not be removed" in caplog.text


@pytest.mark.parametrize("network_state", [None, {"Running": False}])
@pytest.mark.usefixtures("integration")
async def test_rebuild_without_network_container(
    hass: HomeAssistant, docker: FakeDocker, network_state: dict[str, Any] | None
) -> None:
    """Test nothing is touched when the container with the network isn't there."""
    if network_state is None:
        del docker.containers[NETWORK_ID]
    else:
        docker.containers[NETWORK_ID]["State"].update(network_state)

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_key == "shared_network_unavailable"
    assert docker.requests == []


NEEDED_CONTAINERS = pytest.mark.parametrize(
    ("config", "changes", "translation_key"),
    [
        ("HostConfig", {"AutoRemove": True}, "container_auto_removed"),
        ("Config", {"Image": "portainer/portainer-ee:lts"}, "container_needed"),
        ("Config", {"Image": "docker.io/portainer/agent:lts"}, "container_needed"),
        ("Config", {"Labels": {"io.portainer.server": "true"}}, "container_needed"),
        (
            "Config",
            {"Image": "ghcr.io/home-assistant/home-assistant:stable"},
            "container_needed",
        ),
        ("Config", {"Image": "linuxserver/homeassistant"}, "container_needed"),
    ],
)


@NEEDED_CONTAINERS
@pytest.mark.usefixtures("integration")
async def test_rebuild_impossible(
    hass: HomeAssistant,
    docker: FakeDocker,
    mock_portainer_client: AsyncMock,
    config: str,
    changes: dict[str, Any],
    translation_key: str,
) -> None:
    """Test containers that could not be put back are left alone."""
    docker.old[config].update(changes)

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_key == translation_key
    assert docker.requests == []
    mock_portainer_client.image_pull.assert_not_called()


@pytest.mark.usefixtures("integration")
async def test_rebuild_pull_fails(
    hass: HomeAssistant, docker: FakeDocker, mock_portainer_client: AsyncMock
) -> None:
    """Test a failed pull is reported, as Portainer can't pull it with a recreate."""
    mock_portainer_client.image_pull.side_effect = PortainerImagePullError(
        "Failed to pull image: unauthorized"
    )

    with pytest.raises(HomeAssistantError, match="unauthorized"):
        await install(hass)

    assert docker.requests == []
    mock_portainer_client.container_recreate.assert_not_called()


@pytest.mark.usefixtures("integration")
async def test_rebuild_finishes_when_cancelled(
    hass: HomeAssistant, docker: FakeDocker
) -> None:
    """Test a rebuild isn't left half done when what started it is cancelled."""
    task = hass.async_create_task(install(hass))

    def _cancel(key: str) -> None:
        if key == "old stop":
            task.cancel()

    docker.on_request = _cancel
    with pytest.raises(asyncio.CancelledError):
        await task
    await hass.async_block_till_done()

    assert set(docker.containers) == {NETWORK_ID, NEW_ID}


async def test_rebuild_hides_temporary_containers(
    hass: HomeAssistant,
    docker: FakeDocker,
    mock_portainer_client: AsyncMock,
    integration: MockConfigEntry,
) -> None:
    """Test a poll during a rebuild doesn't add the temporary containers."""
    containers = load_json_array_fixture("containers.json")
    template = next(
        cast(dict[str, Any], container)
        for container in containers
        if cast(dict[str, Any], container)["Id"] == CONTAINER_ID
    )
    coordinator = integration.runtime_data
    request = mock_portainer_client._request.side_effect

    async def _request(uri: str, **kwargs: Any) -> Any:
        if uri.endswith("/stop"):
            await coordinator.async_refresh()
        return await request(uri, **kwargs)

    mock_portainer_client._request.side_effect = _request
    mock_portainer_client.get_containers.return_value = [
        *mock_portainer_client.get_containers.return_value,
        *(
            DockerContainer.from_dict({**template, "Id": name, "Names": [f"/{name}"]})
            for name in (OLD_NAME, NEW_NAME)
        ),
    ]
    known: list[set[tuple[int, str]]] = []
    coordinator.async_add_listener(lambda: known.append(set(coordinator.known_containers)))

    await install(hass)

    assert (1, CONTAINER_NAME) in known[0]
    assert not known[0] & {(1, OLD_NAME), (1, NEW_NAME)}


@pytest.mark.usefixtures("integration")
async def test_recreate_service_without_pull(
    hass: HomeAssistant,
    docker: FakeDocker,
    device_registry: DeviceRegistry,
    mock_portainer_client: AsyncMock,
) -> None:
    """Test the service rebuilds the container too, from the image it already has."""
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{TEST_ENTRY}_1_{CONTAINER_NAME}"), TEST_ENTRY
    )
    assert device is not None

    await hass.services.async_call(
        DOMAIN,
        "recreate_container",
        {"container_device_id": device.id},
        blocking=True,
    )

    mock_portainer_client.image_pull.assert_not_called()
    mock_portainer_client.container_recreate.assert_not_called()
    assert set(docker.containers) == {NETWORK_ID, NEW_ID}


@pytest.fixture
def network_docker(
    docker: FakeDocker, mock_portainer_client: AsyncMock
) -> FakeDocker:
    """Set up a container to update whose network two others use."""
    inspect = cast(dict[str, Any], load_json_value_fixture("container_inspect.json"))
    mock_portainer_client.inspect_container.return_value = DockerInspect.from_dict(
        inspect
    )
    docker.old["HostConfig"]["NetworkMode"] = "media_default"
    docker.add("radarr_id", "radarr", CONTAINER_ID)
    docker.add("sonarr_id", "sonarr", CONTAINER_ID)
    docker.images = {"radarr:1.0": "sha256:radarr", "sonarr:1.0": "sha256:sonarr"}

    async def _recreate(**kwargs: Any) -> None:
        docker.requests.append("recreate")
        docker.recreate(CONTAINER_ID)

    mock_portainer_client.container_recreate.side_effect = _recreate
    return docker


# In this order, so the integration is set up with the network users in place
USE_NETWORK = pytest.mark.usefixtures("network_docker", "integration")


@USE_NETWORK
async def test_network_users_reconnected(
    hass: HomeAssistant, network_docker: FakeDocker, mock_portainer_client: AsyncMock
) -> None:
    """Test containers join the network of a container that was recreated."""
    await install(hass)

    # Only the image of the updated container is pulled
    mock_portainer_client.image_pull.assert_called_once_with(1, IMAGE)
    mock_portainer_client.container_recreate.assert_called_once()
    assert network_docker.requests[0] == "recreate"
    assert network_docker.names() == {"sidecar", CONTAINER_NAME, "radarr", "sonarr"}
    for name in ("radarr", "sonarr"):
        container = network_docker.by_name(name)
        assert container["Id"] == f"new:{name}"
        assert container["State"]["Running"] is True
        assert container["Image"] == f"sha256:{name}"
        assert container["HostConfig"] == {
            "Binds": ["/srv/config:/config"],
            "NetworkMode": f"container:{NEW_ID}",
            "RestartPolicy": {"Name": "unless-stopped"},
        }
    assert not [key for key in network_docker.requests if key.endswith("tag")]


@pytest.mark.parametrize("newer_image", ["sha256:newer", None])
@USE_NETWORK
async def test_network_users_keep_their_image(
    hass: HomeAssistant, network_docker: FakeDocker, newer_image: str | None
) -> None:
    """Test reconnecting a container doesn't update it to an image pulled earlier."""
    del network_docker.images["radarr:1.0"]
    if newer_image:
        network_docker.images["radarr:1.0"] = newer_image

    await install(hass)

    radarr = network_docker.by_name("radarr")
    assert radarr["Image"] == "sha256:radarr"
    assert radarr["Config"]["Image"] == "radarr:1.0"
    # The update stays available
    assert network_docker.images["radarr:1.0"] == (newer_image or "sha256:radarr")


@USE_NETWORK
async def test_network_users_image_name_without_tag(
    hass: HomeAssistant, network_docker: FakeDocker
) -> None:
    """Test the name of an image is split into its repository and tag."""
    name = "registry.local:5000/radarr"
    network_docker.containers["radarr_id"]["Config"]["Image"] = name

    await install(hass)

    assert network_docker.images[f"{name}:latest"] == "sha256:radarr"


@USE_NETWORK
async def test_network_users_image_name_not_returned(
    hass: HomeAssistant, network_docker: FakeDocker, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a container is still reconnected when its image name can't be put back."""
    network_docker.images["radarr:1.0"] = "sha256:newer"
    network_docker.errors["sha256:newer tag"] = docker_error("read-only")

    await install(hass)

    assert network_docker.by_name("radarr")["Id"] == "new:radarr"
    assert "radarr:1.0 still means the older image" in caplog.text


@USE_NETWORK
async def test_network_users_stopped_container_stays_stopped(
    hass: HomeAssistant, network_docker: FakeDocker
) -> None:
    """Test a stopped container joins the new network without being started."""
    network_docker.containers["radarr_id"]["State"]["Running"] = False

    await install(hass)

    radarr = network_docker.by_name("radarr")
    assert radarr["HostConfig"]["NetworkMode"] == f"container:{NEW_ID}"
    assert radarr["State"]["Running"] is False


@USE_NETWORK
async def test_network_users_of_network_users(
    hass: HomeAssistant, network_docker: FakeDocker
) -> None:
    """Test containers that use the network through another container."""
    network_docker.add("exporter_id", "exporter", "radarr_id")

    await install(hass)

    exporter = network_docker.by_name("exporter")
    assert exporter["HostConfig"]["NetworkMode"] == "container:new:radarr"
    requests = network_docker.requests
    assert requests.index("new:radarr start") < requests.index("new:exporter start")


@pytest.mark.parametrize("action", ["create", "rename"])
@USE_NETWORK
async def test_network_user_not_reconnected(
    hass: HomeAssistant, network_docker: FakeDocker, action: str
) -> None:
    """Test one container that fails is reported, kept, and doesn't stop the rest."""
    network_docker.add("exporter_id", "exporter", "radarr_id")
    network_docker.errors[f"new:radarr {action}"] = docker_error("no space left")

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_key == "reconnect_failed"
    assert err.value.translation_placeholders is not None
    assert "radarr: no space left" in err.value.translation_placeholders["failures"]
    assert network_docker.names() == {
        "sidecar",
        CONTAINER_NAME,
        "radarr",
        "sonarr",
        "exporter",
    }
    assert network_docker.by_name("radarr")["Id"] == "radarr_id"
    assert network_docker.by_name("sonarr")["Id"] == "new:sonarr"


@USE_NETWORK
async def test_network_user_fails_to_start(
    hass: HomeAssistant, network_docker: FakeDocker
) -> None:
    """Test the new container is kept, as the old one can't start any more either."""
    network_docker.errors["new:radarr start"] = docker_error("device not found")

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_placeholders == {
        "container": CONTAINER_NAME,
        "failures": "radarr: device not found",
    }
    assert network_docker.by_name("radarr")["Id"] == "new:radarr"
    assert network_docker.names() == {"sidecar", CONTAINER_NAME, "radarr", "sonarr"}


@USE_NETWORK
async def test_network_container_down(
    hass: HomeAssistant, network_docker: FakeDocker, mock_portainer_client: AsyncMock
) -> None:
    """Test other containers aren't touched when the recreated one doesn't stay up."""

    async def _recreate(**kwargs: Any) -> None:
        network_docker.recreate(CONTAINER_ID, Restarting=True)

    mock_portainer_client.container_recreate.side_effect = _recreate

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_key == "network_container_down"
    assert err.value.translation_placeholders == {
        "container": CONTAINER_NAME,
        "containers": "radarr, sonarr",
        "error": "it stopped after it started",
    }
    assert network_docker.requests == []


@pytest.mark.parametrize("restart_error", [None, docker_error("timeout")])
@USE_NETWORK
async def test_network_container_put_back(
    hass: HomeAssistant,
    network_docker: FakeDocker,
    mock_portainer_client: AsyncMock,
    restart_error: Exception | None,
) -> None:
    """Test running containers are restarted when Portainer put the old one back."""
    network_docker.containers["sonarr_id"]["State"]["Running"] = False
    if restart_error:
        network_docker.errors["radarr_id restart"] = restart_error

    async def _recreate(**kwargs: Any) -> None:
        network_docker.old["State"]["StartedAt"] = "after"
        raise docker_error("no such device", 500)

    mock_portainer_client.container_recreate.side_effect = _recreate

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert network_docker.requests == ["radarr_id restart"]
    if restart_error:
        assert err.value.translation_key == "reconnect_failed_not_recreated"
        assert err.value.translation_placeholders == {
            "container": CONTAINER_NAME,
            "error": "no such device",
            "failures": "radarr: timeout",
        }
    else:
        assert err.value.translation_key == "request_failed"
        assert err.value.translation_placeholders == {"error": "no such device"}


@USE_NETWORK
async def test_network_container_untouched(
    hass: HomeAssistant, network_docker: FakeDocker, mock_portainer_client: AsyncMock
) -> None:
    """Test nothing else happens when a recreate fails before it stops anything."""
    mock_portainer_client.container_recreate.side_effect = docker_error("denied", 403)

    with pytest.raises(HomeAssistantError, match="denied"):
        await install(hass)

    assert network_docker.requests == []


@USE_NETWORK
async def test_network_container_invalid_auth(
    hass: HomeAssistant, network_docker: FakeDocker, mock_portainer_client: AsyncMock
) -> None:
    """Test a refused token is reported right away."""
    mock_portainer_client.container_recreate.side_effect = PortainerAuthenticationError

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_key == "invalid_auth"
    assert network_docker.requests == []


@USE_NETWORK
async def test_connection_lost_during_recreate(
    hass: HomeAssistant, network_docker: FakeDocker, mock_portainer_client: AsyncMock
) -> None:
    """Test Portainer being reached through the network that is recreated.

    The recreate goes on in Portainer after the connection is lost.
    """
    lost = PortainerConnectionError("Server disconnected")
    looks = 0

    def _come_back(key: str) -> None:
        nonlocal looks
        if key.endswith("json"):
            looks += 1
            if looks == 3:
                network_docker.errors.clear()

    async def _recreate(**kwargs: Any) -> None:
        network_docker.recreate(CONTAINER_ID)
        network_docker.errors[f"{NEW_ID} json"] = lost
        network_docker.on_request = _come_back
        raise lost

    mock_portainer_client.container_recreate.side_effect = _recreate

    await install(hass)

    assert network_docker.by_name("radarr")["Id"] == "new:radarr"


@NEEDED_CONTAINERS
@USE_NETWORK
async def test_network_user_needed(
    hass: HomeAssistant,
    network_docker: FakeDocker,
    mock_portainer_client: AsyncMock,
    config: str,
    changes: dict[str, Any],
    translation_key: str,
) -> None:
    """Test nothing is touched when Portainer or Home Assistant uses the network."""
    network_docker.containers["radarr_id"][config].update(changes)

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_key == translation_key
    assert err.value.translation_placeholders == {
        "container": CONTAINER_NAME,
        "stopped_container": "radarr",
    }
    assert network_docker.requests == []
    mock_portainer_client.image_pull.assert_not_called()
    mock_portainer_client.container_recreate.assert_not_called()
