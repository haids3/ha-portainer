"""Data Update Coordinator for Portainer."""

from abc import abstractmethod
import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
import dataclasses
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import time
from typing import Any, override

from aiohttp import ClientResponseError
from pyportainer import (
    DockerContainerState,
    EndpointStatus,
    ImagePullProgress,
    Portainer,
    PortainerAuthenticationError,
    PortainerConnectionError,
    PortainerError,
    PortainerEventListener,
    PortainerEventListenerResult,
    PortainerTimeoutError,
)
from pyportainer.exceptions import PortainerNotFoundError
from pyportainer.models.docker import (
    DockerContainer,
    DockerContainerStats,
    DockerDFType,
    DockerSystemDF,
    DockerVolume,
    DockerVolumeUsageData,
    LocalImageInformation,
    PortainerImageUpdateStatus,
)
from pyportainer.models.docker_inspect import DockerInfo, DockerInspect, DockerVersion
from pyportainer.models.portainer import Endpoint, PortainerSystemVersion
from pyportainer.models.stacks import Stack
from pyportainer.watcher import PortainerImageWatcher
from yarl import URL

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
import homeassistant.helpers.device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ADD_CONTAINERS,
    CONF_ADD_STACKS,
    CONF_ADD_VOLUMES,
    CONF_REMOVE_STALE_DEVICES,
    CONF_STALE_DEVICE_GRACE,
    CONTAINER_STATE_ACTIONS,
    DEFAULT_ADD_CONTAINERS,
    DEFAULT_ADD_STACKS,
    DEFAULT_ADD_VOLUMES,
    DEFAULT_NAME,
    DEFAULT_REMOVE_STALE_DEVICES,
    DEFAULT_STALE_DEVICE_GRACE,
    DOMAIN,
)
from .rebuild import (
    ContainerAutoRemovedError,
    ContainerNeededError,
    ContainerRebuildError,
    ContainerRebuilder,
    NetworkContainerDownError,
    ReconnectError,
    SharedNetworkUnavailableError,
    container_name,
    shares_container_network,
    temporary_names,
)
from .util import error_reason, image_reference, sanitize_container_name, with_tag

type PortainerConfigEntry = ConfigEntry[PortainerCoordinator]

_LOGGER = logging.getLogger(__name__)

DEFAULT_RECREATE_TIMEOUT = timedelta(minutes=10)

DEFAULT_SCAN_INTERVAL = timedelta(seconds=60)
DEFAULT_DF_SCAN_INTERVAL = timedelta(minutes=30)
# Portainer checks GitHub for the latest release on every version request
DEFAULT_VERSION_SCAN_INTERVAL = timedelta(hours=6)

MODEL_ENDPOINT = "Endpoint"
MODEL_STACK = "Stack"
MODEL_CONTAINER = "Container"
MODEL_VOLUME = "Volume"


@dataclass
class PortainerCoordinatorData:
    """Data class for Portainer Coordinator."""

    id: int
    name: str | None
    endpoint: Endpoint
    containers: dict[str, PortainerContainerData]
    docker_version: DockerVersion
    docker_info: DockerInfo
    stacks: dict[str, PortainerStackData]
    volumes: dict[str, PortainerVolumeData]


@dataclass(slots=True, frozen=True)
class ContainerDockerEvent:
    """A classified Docker event applied to a single container."""

    action: str
    occurred_at: datetime


@dataclass(slots=True)
class PortainerContainerData:
    """Container data held by the Portainer coordinator."""

    container: DockerContainer
    container_inspect: DockerInspect
    local_image: LocalImageInformation
    stack: Stack | None
    stats: DockerContainerStats | None
    stats_pre: DockerContainerStats | None
    image_status: PortainerImageUpdateStatus | None = None
    last_docker_event: ContainerDockerEvent | None = None


@dataclass(slots=True)
class PortainerStackData:
    """Stack data held by the Portainer coordinator."""

    stack: Stack
    container_count: int = 0


@dataclass(slots=True)
class PortainerVolumeData:
    """Volume data held by the Portainer coordinator."""

    volume: DockerVolume


@contextmanager
def _map_rebuild_errors(container_data: PortainerContainerData) -> Generator[None]:
    """Map the errors of rebuilding containers to HomeAssistantError."""
    placeholders = {
        "container": sanitize_container_name(container_data.container.names[0])
    }
    try:
        yield
    except SharedNetworkUnavailableError as err:
        translation_key = "shared_network_unavailable"
        error: Exception = err
    except (ContainerNeededError, ContainerAutoRemovedError) as err:
        translation_key = (
            "container_needed"
            if isinstance(err, ContainerNeededError)
            else "container_auto_removed"
        )
        placeholders["stopped_container"] = str(err)
        error = err
    except ContainerRebuildError as err:
        translation_key = "rebuild_failed"
        placeholders["error"] = error_reason(err.error)
        if err.restore_error is not None:
            translation_key = "rebuild_not_restored"
            placeholders["restore_error"] = error_reason(err.restore_error)
        error = err
    except NetworkContainerDownError as err:
        translation_key = "network_container_down"
        placeholders["containers"] = ", ".join(err.containers)
        placeholders["error"] = (
            error_reason(err.error) if err.error else "it stopped after it started"
        )
        error = err
    except ReconnectError as err:
        translation_key = "reconnect_failed"
        placeholders["failures"] = "; ".join(
            f"{name}: {reason}" for name, reason in err.failures.items()
        )
        if err.error is not None:
            translation_key = "reconnect_failed_not_recreated"
            placeholders["error"] = error_reason(err.error)
        error = err
    else:
        return
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=translation_key,
        translation_placeholders=placeholders,
    ) from error


class PortainerBaseCoordinator[_DataT](DataUpdateCoordinator[_DataT]):
    """Base coordinator for Portainer."""

    config_entry: PortainerConfigEntry
    _update_interval: timedelta

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: PortainerConfigEntry,
        portainer: Portainer,
    ) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=self._update_interval,
        )
        self.portainer = portainer

        self.known_endpoints: set[int] = set()
        self.known_containers: set[tuple[int, str]] = set()
        self.known_stacks: set[tuple[int, str, int]] = set()
        self.known_volumes: set[tuple[int, str]] = set()

        self.new_endpoints_callbacks: list[
            Callable[[list[PortainerCoordinatorData]], None]
        ] = []
        self.new_containers_callbacks: list[
            Callable[
                [list[tuple[PortainerCoordinatorData, PortainerContainerData]]], None
            ]
        ] = []
        self.new_stacks_callbacks: list[
            Callable[[list[tuple[PortainerCoordinatorData, PortainerStackData]]], None]
        ] = []
        self.new_volumes_callbacks: list[
            Callable[[list[tuple[PortainerCoordinatorData, PortainerVolumeData]]], None]
        ] = []

    @override
    async def _async_setup(self) -> None:
        """Set up the Portainer Data Update Coordinator."""
        try:
            await self.portainer.portainer_system_status()
        except PortainerAuthenticationError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="invalid_auth",
            ) from err
        except PortainerConnectionError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
            ) from err
        except PortainerTimeoutError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="timeout_connect",
            ) from err

    @abstractmethod
    async def update_data(self) -> _DataT:
        """Update coordinator data."""

    @override
    async def _async_update_data(self) -> _DataT:
        """Fetch per coordinator specific data."""
        try:
            return await self.update_data()
        except PortainerAuthenticationError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="invalid_auth",
            ) from err
        except PortainerConnectionError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
            ) from err
        except PortainerTimeoutError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="timeout_connect",
            ) from err

    async def async_call_portainer(self, coroutine: Awaitable[Any]) -> None:
        """Await a Portainer call, mapping library errors to HomeAssistantError."""
        try:
            await coroutine
        except PortainerAuthenticationError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="invalid_auth",
            ) from err
        except PortainerTimeoutError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="timeout_connect",
            ) from err
        except PortainerError as err:
            # Portainer answers with an error when Docker refuses something, which
            # pyportainer raises as a connection error too
            if isinstance(err, PortainerConnectionError) and not isinstance(
                err.__cause__, ClientResponseError
            ):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="cannot_connect",
                ) from err
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="request_failed",
                translation_placeholders={"error": error_reason(err)},
            ) from err


class PortainerCoordinator(
    PortainerBaseCoordinator[dict[int, PortainerCoordinatorData]]
):
    """Data Update Coordinator for Portainer."""

    config_entry: PortainerConfigEntry
    docker_disk_space: PortainerDockerDiskSpaceCoordinator | None = None
    system_version: PortainerSystemVersionCoordinator | None = None
    watcher: PortainerImageWatcher | None = None
    _update_interval = DEFAULT_SCAN_INTERVAL

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: PortainerConfigEntry,
        portainer: Portainer,
        actions: Portainer | None = None,
        prunes: Portainer | None = None,
    ) -> None:
        """Initialize."""
        super().__init__(hass, config_entry, portainer)
        # For actions, whose failed requests must not be repeated: each retry of a
        # recreate stops and restarts the container again
        self.actions = actions or portainer
        # For prunes, which can take many minutes to answer
        self.prunes = prunes or self.actions
        self._image_cache: dict[
            tuple[int, str], tuple[float, LocalImageInformation]
        ] = {}
        self._image_status_cache: dict[
            tuple[int, str], tuple[float, PortainerImageUpdateStatus]
        ] = {}
        self._event_listeners: dict[int, PortainerEventListener] = {}
        self._event_listeners_enabled = False
        self._container_ids_by_endpoint: dict[int, dict[str, str]] = {}
        # Names containers only have while they are rebuilt, by endpoint
        self._temporary_names: set[tuple[int, str]] = set()
        self._rebuild_lock = asyncio.Lock()
        # Last successful fetch per endpoint, kept across timed-out polls
        self._last_endpoint_data: dict[int, PortainerCoordinatorData] = {}

        options = config_entry.options
        self.add_containers: bool = options.get(
            CONF_ADD_CONTAINERS, DEFAULT_ADD_CONTAINERS
        )
        self.add_stacks: bool = options.get(CONF_ADD_STACKS, DEFAULT_ADD_STACKS)
        self.add_volumes: bool = options.get(CONF_ADD_VOLUMES, DEFAULT_ADD_VOLUMES)
        self.remove_stale_devices: bool = options.get(
            CONF_REMOVE_STALE_DEVICES, DEFAULT_REMOVE_STALE_DEVICES
        )
        self.stale_device_grace = timedelta(
            minutes=options.get(CONF_STALE_DEVICE_GRACE, DEFAULT_STALE_DEVICE_GRACE)
        ).total_seconds()
        # Monotonic time a device was first seen without its Docker resource
        self._stale_since: dict[str, float] = {}

    @override
    async def update_data(self) -> dict[int, PortainerCoordinatorData]:
        """Fetch data from Portainer API."""
        _LOGGER.debug(
            "Fetching data from Portainer API: %s", self.config_entry.data[CONF_URL]
        )

        try:
            endpoints = await self.portainer.get_endpoints()
        except PortainerAuthenticationError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="invalid_auth",
            ) from err
        except PortainerConnectionError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
            ) from err

        mapped_endpoints: dict[int, PortainerCoordinatorData] = {}
        timed_out_endpoints: set[int] = set()
        offline_endpoints: set[int] = set()
        for endpoint in endpoints:
            if endpoint.status == EndpointStatus.DOWN:
                _LOGGER.debug(
                    "Skipping offline endpoint: %s (ID: %d)",
                    endpoint.name,
                    endpoint.id,
                )
                offline_endpoints.add(endpoint.id)
                continue

            try:
                containers, docker_version, docker_info = await asyncio.gather(
                    self.portainer.get_containers(endpoint.id),
                    self.portainer.docker_version(endpoint.id),
                    self.portainer.docker_info(endpoint.id),
                )
                containers = [
                    container
                    for container in containers
                    if (endpoint.id, sanitize_container_name(container.names[0]))
                    not in self._temporary_names
                ]
                # The verbose volume disk usage call is slow, skip it when unused
                docker_system_df: DockerSystemDF | None = None
                volumes: list[DockerVolume] = []
                if self.add_volumes:
                    docker_system_df, volumes = await asyncio.gather(
                        self.portainer.docker_system_df(
                            endpoint.id, data_type=DockerDFType.VOLUME, verbose=True
                        ),
                        self.portainer.get_volumes(endpoint.id),
                    )

                stack_requests = [self.portainer.get_stacks(endpoint_id=endpoint.id)]
                swarm_id = (
                    docker_info.swarm.cluster.get("ID")
                    if docker_info.swarm
                    and docker_info.swarm.control_available
                    and docker_info.swarm.cluster
                    else None
                )
                if swarm_id:
                    stack_requests.append(
                        self.portainer.get_stacks(
                            endpoint_id=endpoint.id, swarm_id=swarm_id
                        )
                    )

                stacks = [
                    stack
                    for result in await asyncio.gather(*stack_requests)
                    for stack in result
                ]

                prev_endpoint = self._last_endpoint_data.get(endpoint.id)
                container_map: dict[str, PortainerContainerData] = {}
                stack_map: dict[str, PortainerStackData] = {
                    stack.name: PortainerStackData(stack=stack, container_count=0)
                    for stack in stacks
                }

                inspects = await asyncio.gather(
                    *(
                        self._none_if_gone(
                            self.portainer.inspect_container(endpoint.id, container.id)
                        )
                        for container in containers
                    )
                )
                # Containers can be removed or recreated right after they were listed
                container_inspects = {
                    sanitize_container_name(container.names[0]): inspect
                    for container, inspect in zip(containers, inspects, strict=True)
                    if inspect is not None
                }
                containers = [
                    container
                    for container in containers
                    if sanitize_container_name(container.names[0]) in container_inspects
                ]
                local_images = dict(
                    zip(
                        container_inspects,
                        await asyncio.gather(
                            *(
                                self._get_local_image(
                                    endpoint.id, str(container_inspect.image)
                                )
                                for container_inspect in container_inspects.values()
                            )
                        ),
                        strict=False,
                    )
                )

                # Map containers, started and stopped
                for container in containers:
                    container_name = sanitize_container_name(container.names[0])
                    prev_container = (
                        prev_endpoint.containers.get(container_name)
                        if prev_endpoint
                        else None
                    )

                    container_inspect = container_inspects[container_name]
                    local_image = local_images[container_name]

                    image_status = await self._get_image_status(
                        endpoint.id,
                        container,
                        image_reference(container, container_inspect),
                    )

                    # Check if container belongs to a stack via docker compose label
                    stack_name: str | None = (
                        container.labels.get("com.docker.compose.project")
                        or container.labels.get("com.docker.stack.namespace")
                        if container.labels
                        else None
                    )
                    if stack_name and (stack_data := stack_map.get(stack_name)):
                        stack_data.container_count += 1

                    container_map[container_name] = PortainerContainerData(
                        container=container,
                        container_inspect=container_inspect,
                        local_image=local_image,
                        stats=None,
                        stats_pre=prev_container.stats if prev_container else None,
                        image_status=image_status,
                        stack=stack_map[stack_name].stack
                        if stack_name and stack_name in stack_map
                        else None,
                    )

                volume_usage_map = {
                    item["Name"]: item
                    for item in (
                        docker_system_df.volume_disk_usage.items
                        if docker_system_df
                        else None
                    )
                    or []
                }
                volume_map: dict[str, PortainerVolumeData] = {}
                for volume in volumes:
                    if item := volume_usage_map.get(volume.name):
                        volume.usage_data = DockerVolumeUsageData(
                            size=item["UsageData"]["Size"],
                            ref_count=item["UsageData"]["RefCount"],
                        )
                    volume_map[volume.name] = PortainerVolumeData(volume=volume)

                # Separately fetch stats for active containers
                active_containers = [
                    container
                    for container in containers
                    if container.state
                    in (DockerContainerState.RUNNING, DockerContainerState.PAUSED)
                ]
                if active_containers:
                    container_stats = dict(
                        zip(
                            (
                                sanitize_container_name(container.names[0])
                                for container in active_containers
                            ),
                            await asyncio.gather(
                                *(
                                    self._none_if_gone(
                                        self.portainer.container_stats(
                                            endpoint_id=endpoint.id,
                                            container_id=container.id,
                                        )
                                    )
                                    for container in active_containers
                                )
                            ),
                            strict=False,
                        )
                    )

                    # Now assign stats to the containers
                    for container_name, stats in container_stats.items():
                        container_map[container_name].stats = stats

                self._container_ids_by_endpoint[endpoint.id] = {
                    data.container.id: name for name, data in container_map.items()
                }

                mapped_endpoints[endpoint.id] = PortainerCoordinatorData(
                    id=endpoint.id,
                    name=endpoint.name,
                    endpoint=endpoint,
                    containers=container_map,
                    docker_version=docker_version,
                    docker_info=docker_info,
                    volumes=volume_map,
                    stacks=stack_map,
                )
            except PortainerTimeoutError:
                _LOGGER.warning(
                    "Timed out fetching data for endpoint: %s (ID: %d). Skipping data fetch",
                    endpoint.name,
                    endpoint.id,
                )
                timed_out_endpoints.add(endpoint.id)
                continue

        self._last_endpoint_data = {
            endpoint_id: data
            for endpoint_id, data in self._last_endpoint_data.items()
            if endpoint_id in timed_out_endpoints
        } | mapped_endpoints
        self._async_add_remove_endpoints(
            mapped_endpoints, timed_out_endpoints | offline_endpoints
        )
        self._async_sync_event_listeners(mapped_endpoints)

        return mapped_endpoints

    def async_register_endpoint_and_stack_devices(
        self,
        mapped_endpoints: dict[int, PortainerCoordinatorData],
        endpoint_ids: set[int],
        stack_keys: set[tuple[int, str, int]],
    ) -> None:
        """Register endpoint and stack devices.

        Must run for an endpoint/stack before any entity that resolves it
        as its via device is constructed, both during initial setup and
        when a later refresh discovers new endpoints or stacks.
        """
        device_registry = dr.async_get(self.hass)

        for endpoint_id in endpoint_ids:
            endpoint = mapped_endpoints[endpoint_id].endpoint
            device_registry.async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                identifiers={(DOMAIN, f"{self.config_entry.entry_id}_{endpoint_id}")},
                configuration_url=URL(
                    f"{self.config_entry.data[CONF_URL]}#!/{endpoint_id}/docker/dashboard"
                ),
                manufacturer=DEFAULT_NAME,
                model="Endpoint",
                name=endpoint.name,
                entry_type=DeviceEntryType.SERVICE,
            )

        for endpoint_id, stack_name, _stack_id in stack_keys:
            stack = mapped_endpoints[endpoint_id].stacks[stack_name].stack
            device_registry.async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                identifiers={
                    (
                        DOMAIN,
                        f"{self.config_entry.entry_id}_{endpoint_id}_stack_{stack.id}",
                    )
                },
                configuration_url=URL(
                    f"{self.config_entry.data[CONF_URL]}#!/{endpoint_id}/docker/stacks/{stack.name}"
                ),
                manufacturer=DEFAULT_NAME,
                model="Stack",
                name=stack.name,
                via_device_id=dr.async_get_device_id_by_identifier(
                    self.hass,
                    (DOMAIN, f"{self.config_entry.entry_id}_{endpoint_id}"),
                    config_entry_id=self.config_entry.entry_id,
                ),
            )

    def _async_add_remove_endpoints(
        self,
        mapped_endpoints: dict[int, PortainerCoordinatorData],
        preserved_endpoints: set[int],
    ) -> None:
        """Add new endpoints and resources, remove stale devices.

        Preserved (timed-out or offline) endpoints keep their known entities and
        devices, so they aren't added again or removed while unreachable.
        """
        current_endpoints = {endpoint.id for endpoint in mapped_endpoints.values()}
        # The stack ID is part of the key because it is part of the stack device
        # identifier; a stack recreated with the same name but a new ID must be
        # detected as new so its device is (re)registered before entities resolve it.
        current_stacks = (
            {
                (endpoint.id, stack_name, stack_data.stack.id)
                for endpoint in mapped_endpoints.values()
                for stack_name, stack_data in endpoint.stacks.items()
            }
            if self.add_stacks
            else set()
        )
        current_containers = (
            {
                (endpoint.id, container_name)
                for endpoint in mapped_endpoints.values()
                for container_name in endpoint.containers
            }
            if self.add_containers
            else set()
        )
        current_volumes = (
            {
                (endpoint.id, volume_name)
                for endpoint in mapped_endpoints.values()
                for volume_name in endpoint.volumes
            }
            if self.add_volumes
            else set()
        )

        new_endpoints = current_endpoints - self.known_endpoints
        new_stacks = current_stacks - self.known_stacks
        new_containers = current_containers - self.known_containers
        new_volumes = current_volumes - self.known_volumes

        if new_endpoints or new_stacks:
            # Register devices before any callback below constructs an
            # entity that resolves one of them as its via device.
            self.async_register_endpoint_and_stack_devices(
                mapped_endpoints, new_endpoints, new_stacks
            )

        if new_endpoints:
            _LOGGER.debug("New endpoints found: %s", new_endpoints)
            self.known_endpoints.update(new_endpoints)
            new_endpoint_data = [
                mapped_endpoints[endpoint_id] for endpoint_id in new_endpoints
            ]
            for endpoint_callback in self.new_endpoints_callbacks:
                endpoint_callback(new_endpoint_data)

        if new_containers:
            _LOGGER.debug("New containers found: %s", new_containers)
            self.known_containers.update(new_containers)
            new_container_data = [
                (
                    mapped_endpoints[endpoint_id],
                    mapped_endpoints[endpoint_id].containers[name],
                )
                for endpoint_id, name in new_containers
            ]
            for container_callback in self.new_containers_callbacks:
                container_callback(new_container_data)

        if new_volumes:
            _LOGGER.debug("New volumes found: %s", new_volumes)
            self.known_volumes.update(new_volumes)
            new_volume_data = [
                (
                    mapped_endpoints[endpoint_id],
                    mapped_endpoints[endpoint_id].volumes[name],
                )
                for endpoint_id, name in new_volumes
            ]
            for volume_callback in self.new_volumes_callbacks:
                volume_callback(new_volume_data)

        if new_stacks:
            _LOGGER.debug("New stacks found: %s", new_stacks)
            self.known_stacks.update(new_stacks)
            new_stack_data = [
                (
                    mapped_endpoints[endpoint_id],
                    mapped_endpoints[endpoint_id].stacks[name],
                )
                for endpoint_id, name, _stack_id in new_stacks
            ]
            for stack_callback in self.new_stacks_callbacks:
                stack_callback(new_stack_data)

        self._async_remove_stale_devices(
            self._identifiers(
                current_endpoints, current_stacks, current_containers, current_volumes
            ),
            preserved_endpoints,
        )

    def _identifiers(
        self,
        endpoints: set[int],
        stacks: set[tuple[int, str, int]],
        containers: set[tuple[int, str]],
        volumes: set[tuple[int, str]],
    ) -> set[str]:
        """Return the device identifiers of the given resources."""
        return (
            {self._endpoint_identifier(endpoint_id) for endpoint_id in endpoints}
            | {self._stack_identifier(*key) for key in stacks}
            | {self._container_identifier(*key) for key in containers}
            | {self._volume_identifier(*key) for key in volumes}
        )

    def current_identifiers(self) -> set[str]:
        """Return the device identifiers of resources that currently exist."""
        return self._identifiers(
            set(self.data),
            {
                (endpoint.id, name, stack_data.stack.id)
                for endpoint in self.data.values()
                for name, stack_data in endpoint.stacks.items()
            }
            if self.add_stacks
            else set(),
            {
                (endpoint.id, name)
                for endpoint in self.data.values()
                for name in endpoint.containers
            }
            if self.add_containers
            else set(),
            {
                (endpoint.id, name)
                for endpoint in self.data.values()
                for name in endpoint.volumes
            }
            if self.add_volumes
            else set(),
        )

    def tracked_containers(
        self,
    ) -> list[tuple[PortainerCoordinatorData, PortainerContainerData]]:
        """Return the containers that have entities."""
        return [
            (self.data[endpoint_id], self.data[endpoint_id].containers[name])
            for endpoint_id, name in self.known_containers
            if endpoint_id in self.data and name in self.data[endpoint_id].containers
        ]

    def tracked_stacks(
        self,
    ) -> list[tuple[PortainerCoordinatorData, PortainerStackData]]:
        """Return the stacks that have entities."""
        return [
            (self.data[endpoint_id], self.data[endpoint_id].stacks[name])
            for endpoint_id, name, _stack_id in self.known_stacks
            if endpoint_id in self.data and name in self.data[endpoint_id].stacks
        ]

    def tracked_volumes(
        self,
    ) -> list[tuple[PortainerCoordinatorData, PortainerVolumeData]]:
        """Return the volumes that have entities."""
        return [
            (self.data[endpoint_id], self.data[endpoint_id].volumes[name])
            for endpoint_id, name in self.known_volumes
            if endpoint_id in self.data and name in self.data[endpoint_id].volumes
        ]

    def _endpoint_identifier(self, endpoint_id: int) -> str:
        return f"{self.config_entry.entry_id}_{endpoint_id}"

    def _stack_identifier(self, endpoint_id: int, _name: str, stack_id: int) -> str:
        return f"{self.config_entry.entry_id}_{endpoint_id}_stack_{stack_id}"

    def _container_identifier(self, endpoint_id: int, name: str) -> str:
        return f"{self.config_entry.entry_id}_{endpoint_id}_{name}"

    def _volume_identifier(self, endpoint_id: int, name: str) -> str:
        return f"{self.config_entry.entry_id}_{endpoint_id}_volume_{name}"

    @callback
    def _async_remove_stale_devices(
        self, current_identifiers: set[str], preserved_endpoints: set[int]
    ) -> None:
        """Remove devices whose Docker resource is gone or whose type is disabled.

        Devices of a disabled type are removed right away. Others are removed once
        their resource has been gone for the grace period, so briefly recreated
        containers keep their device, entities and customizations, unless stale
        device removal is turned off.
        """
        enabled_by_model = {
            MODEL_ENDPOINT: True,
            MODEL_STACK: self.add_stacks,
            MODEL_CONTAINER: self.add_containers,
            MODEL_VOLUME: self.add_volumes,
        }
        preserved_prefixes = tuple(
            self._endpoint_identifier(endpoint_id) + "_"
            for endpoint_id in preserved_endpoints
        )
        preserved_identifiers = {
            self._endpoint_identifier(endpoint_id)
            for endpoint_id in preserved_endpoints
        }
        now = time.monotonic()
        device_registry = dr.async_get(self.hass)
        stale_since: dict[str, float] = {}
        removed_identifiers: set[str] = set()

        for device in dr.async_entries_for_config_entry(
            device_registry, self.config_entry.entry_id
        ):
            if device.model not in enabled_by_model:
                continue
            identifiers = {
                identifier
                for domain, identifier in device.identifiers
                if domain == DOMAIN
            }
            if identifiers & (current_identifiers | preserved_identifiers) or any(
                identifier.startswith(preserved_prefixes) for identifier in identifiers
            ):
                continue

            if enabled_by_model[device.model]:
                if not self.remove_stale_devices:
                    continue
                first_seen = self._stale_since.get(device.id, now)
                if now - first_seen < self.stale_device_grace:
                    stale_since[device.id] = first_seen
                    continue

            _LOGGER.debug("Removing stale %s device: %s", device.model, device.name)
            device_registry.async_remove_device(device.id)
            removed_identifiers |= identifiers

        self._stale_since = stale_since
        self.async_forget_identifiers(removed_identifiers)

    @callback
    def async_forget_identifiers(self, removed_identifiers: set[str]) -> None:
        """Forget removed devices, so they are added again if they come back."""
        if not removed_identifiers:
            return
        self.known_endpoints = {
            key
            for key in self.known_endpoints
            if self._endpoint_identifier(key) not in removed_identifiers
        }
        self.known_stacks = {
            key
            for key in self.known_stacks
            if self._stack_identifier(*key) not in removed_identifiers
        }
        self.known_containers = {
            key
            for key in self.known_containers
            if self._container_identifier(*key) not in removed_identifiers
        }
        self.known_volumes = {
            key
            for key in self.known_volumes
            if self._volume_identifier(*key) not in removed_identifiers
        }

    async def async_recreate_container(
        self,
        endpoint_id: int,
        container_data: PortainerContainerData,
        on_progress: Callable[[int | None], None] | None = None,
        timeout: timedelta = DEFAULT_RECREATE_TIMEOUT,
        pull_image: bool = True,
    ) -> None:
        """Pull the image of a container, then recreate the container with it.

        Portainer pulls the image the container reports, which it cannot do once
        Docker reports a bare image ID, so the image is pulled by the name the
        container was created from instead.

        Portainer cannot recreate containers that share the network of another one,
        so those are rebuilt here. Without Portainer's recreate, there is no other
        way to pull their image either. Containers that use the network of the
        recreated container are connected to it again.
        """
        container_id = container_data.container.id
        rebuild = shares_container_network(container_data.container_inspect)
        rebuilder = ContainerRebuilder(self.actions, endpoint_id, timeout)
        with _map_rebuild_errors(container_data):
            if rebuild:
                await rebuilder.async_check_replaceable(container_id)
            has_network_users = bool(await rebuilder.async_network_users(container_id))

        config = container_data.container_inspect.config
        pulled = bool(
            pull_image
            and config
            and config.image
            and await self._async_pull_image(
                endpoint_id, config.image, on_progress, can_fall_back=not rebuild
            )
        )

        async def recreate() -> None:
            if rebuild:
                await rebuilder.async_rebuild(container_id)
                return
            await self.actions.container_recreate(
                endpoint_id=endpoint_id,
                container_id=container_id,
                timeout=timeout,
                pull_image=pull_image and not pulled,
            )

        if not rebuild and not has_network_users:
            await recreate()
            return
        # Stopping halfway, for example when an automation is restarted, would leave
        # containers stopped
        await asyncio.shield(
            self.hass.async_create_task(
                self._async_recreate_shared_network(
                    endpoint_id, container_data, rebuilder, recreate
                ),
                "portainer_plus_recreate_shared_network",
            )
        )

    async def _async_recreate_shared_network(
        self,
        endpoint_id: int,
        container_data: PortainerContainerData,
        rebuilder: ContainerRebuilder,
        recreate: Callable[[], Awaitable[None]],
    ) -> None:
        """Recreate a container that shares its network with others."""
        container_id = container_data.container.id
        # Two at a time could work on the same containers
        async with self._rebuild_lock:
            with _map_rebuild_errors(container_data):
                network_users = await rebuilder.async_network_users(container_id)
                self._temporary_names = {
                    (endpoint_id, temporary_name)
                    for name in (
                        sanitize_container_name(container_data.container.names[0]),
                        *(
                            container_name(user)
                            for group in network_users
                            for user in group
                        ),
                    )
                    for temporary_name in temporary_names(name)
                }
                try:
                    if network_users:
                        await rebuilder.async_recreate_network_container(
                            container_id, network_users, recreate
                        )
                    else:
                        await recreate()
                finally:
                    self._temporary_names = set()

    async def _async_pull_image(
        self,
        endpoint_id: int,
        image: str,
        on_progress: Callable[[int | None], None] | None,
        can_fall_back: bool,
    ) -> bool:
        """Pull an image, reporting its progress in percent.

        Return False when Portainer has to pull it instead, for example from a
        private registry, whose credentials Portainer only adds to its own pulls.
        Raise the error if Portainer cannot do that.
        """
        progress = ImagePullProgress()
        try:
            async with asyncio.timeout(DEFAULT_RECREATE_TIMEOUT.total_seconds()):
                async for event in self.actions.image_pull(
                    endpoint_id, with_tag(image)
                ):
                    percentage = int(progress.update(event))
                    if on_progress is not None:
                        on_progress(percentage)
        except TimeoutError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="timeout_connect",
            ) from err
        except PortainerAuthenticationError, PortainerTimeoutError:
            raise
        except PortainerError as err:
            if not can_fall_back:
                raise
            _LOGGER.debug("Letting Portainer pull %s instead: %s", image, err)
            if on_progress is not None:
                on_progress(None)
            return False
        if on_progress is not None:
            on_progress(100)
        return True

    @staticmethod
    async def _none_if_gone[T](request: Awaitable[T]) -> T | None:
        """Await a request about a container, or return None if it no longer exists."""
        try:
            return await request
        except PortainerNotFoundError:
            return None

    async def _get_local_image(
        self, endpoint_id: int, image: str
    ) -> LocalImageInformation:
        """Fetch local image data, reusing the cache until the watcher checks again."""
        if cached := self._image_cache.get((endpoint_id, image)):
            cached_at, local_image = cached
            if (
                self.watcher is None
                or self.watcher.last_check is None
                or cached_at >= self.watcher.last_check
            ):
                _LOGGER.debug(
                    "Using cached local image for endpoint %d, image %s",
                    endpoint_id,
                    image,
                )
                return local_image

        try:
            local_image = await self.portainer.get_image(endpoint_id, image)
        except PortainerNotFoundError:
            # A container outlives its image when that is removed by force
            _LOGGER.debug("Image %s is gone from endpoint %d", image, endpoint_id)
            return LocalImageInformation(id=image)
        self._image_cache[(endpoint_id, image)] = (
            time.time(),
            local_image,
        )
        return local_image

    async def _get_image_status(
        self, endpoint_id: int, container: DockerContainer, image: str | None
    ) -> PortainerImageUpdateStatus | None:
        """Return the image update status, checking containers the watcher has not seen."""
        if self.watcher is None:
            return None

        if result := self.watcher.results.get((endpoint_id, container.id)):
            return result.status

        # The watcher has no result for a container it has not seen yet, as a
        # recreated one gets a new ID, or whose image Docker reports as a bare ID,
        # which the registry cannot look up. Check its image by name instead.
        if (
            self.watcher.last_check is None
            or container.state != DockerContainerState.RUNNING
            or not image
        ):
            return None

        cache_key = (endpoint_id, image)
        if cached := self._image_status_cache.get(cache_key):
            cached_at, image_status = cached
            if cached_at >= self.watcher.last_check:
                return image_status

        try:
            image_status = await self.portainer.container_image_status(
                endpoint_id, image
            )
        except PortainerError as err:
            _LOGGER.debug(
                "Failed to check image %s on endpoint %d: %s",
                image,
                endpoint_id,
                err,
            )
            return None

        self._image_status_cache[cache_key] = (time.time(), image_status)
        return image_status

    def _async_sync_event_listeners(
        self, mapped_endpoints: dict[int, PortainerCoordinatorData]
    ) -> None:
        """Start/stop per-endpoint Docker event listeners to match up endpoints."""
        current_endpoints = set(mapped_endpoints)

        for endpoint_id in self._event_listeners.keys() - current_endpoints:
            self._event_listeners.pop(endpoint_id).stop()
            self._container_ids_by_endpoint.pop(endpoint_id, None)

        for endpoint_id in current_endpoints - self._event_listeners.keys():
            listener = PortainerEventListener(
                self.portainer,
                endpoint_id=endpoint_id,
                event_types=["container"],
            )
            listener.register_callback(self._async_handle_docker_event)
            self._event_listeners[endpoint_id] = listener
            if self._event_listeners_enabled:
                listener.start()

    @callback
    def async_start_event_listeners(self) -> None:
        """Start all tracked event listeners."""
        self._event_listeners_enabled = True
        for listener in self._event_listeners.values():
            listener.start()

    @callback
    def async_stop_event_listeners(self) -> None:
        """Stop all tracked event listeners."""
        for listener in self._event_listeners.values():
            listener.stop()

    async def _async_handle_docker_event(
        self, result: PortainerEventListenerResult
    ) -> None:
        """React to a single Docker event pushed by a per-endpoint listener."""
        event, endpoint_id = result.event, result.endpoint_id

        if event.action is None or (
            event.action not in CONTAINER_STATE_ACTIONS
            and not event.action.startswith("health_status")
        ):
            return

        _LOGGER.debug(
            "Received Docker event for endpoint %d: %s",
            endpoint_id,
            event,
        )

        actor_id = event.actor.id if event.actor else None
        container_name = (
            self._container_ids_by_endpoint.get(endpoint_id, {}).get(actor_id)
            if actor_id is not None
            else None
        )

        if (
            container_name is None
            or (endpoint_data := self.data.get(endpoint_id)) is None
            or (container_data := endpoint_data.containers.get(container_name)) is None
        ):
            return

        if (new_state := CONTAINER_STATE_ACTIONS.get(event.action)) is not None:
            container_data.container = dataclasses.replace(
                container_data.container, state=new_state
            )

        updated_containers = dict(endpoint_data.containers)
        updated_containers[container_name] = dataclasses.replace(
            container_data,
            container=container_data.container,
            last_docker_event=ContainerDockerEvent(
                action=(
                    f"health_status_{event.action.rsplit(': ', 1)[-1]}"
                    if event.action.startswith("health_status")
                    else event.action
                ),
                occurred_at=dt_util.utcnow(),
            ),
        )
        merged = dict(self.data)
        merged[endpoint_id] = dataclasses.replace(
            endpoint_data, containers=updated_containers
        )
        self.data = merged
        self.async_update_listeners()


class PortainerDockerDiskSpaceCoordinator(
    PortainerBaseCoordinator[dict[int, DockerSystemDF]]
):
    """Data Update Coordinator for Docker disk space."""

    config_entry: PortainerConfigEntry
    _update_interval = DEFAULT_DF_SCAN_INTERVAL

    @override
    async def update_data(self) -> dict[int, DockerSystemDF]:
        """Fetch Docker disk space data independently from Portainer API."""
        endpoints = await self.portainer.get_endpoints()
        results: dict[int, DockerSystemDF] = {}
        for endpoint in endpoints:
            if endpoint.status == EndpointStatus.DOWN:
                continue
            try:
                results[endpoint.id] = await self.portainer.docker_system_df(
                    endpoint.id
                )
            except PortainerTimeoutError:
                _LOGGER.warning(
                    "Timed out fetching DF data for endpoint: %s (ID: %d). Skipping data fetch",
                    endpoint.name,
                    endpoint.id,
                )
                continue
        return results


class PortainerSystemVersionCoordinator(
    PortainerBaseCoordinator[PortainerSystemVersion]
):
    """Data Update Coordinator for the Portainer version."""

    config_entry: PortainerConfigEntry
    _update_interval = DEFAULT_VERSION_SCAN_INTERVAL

    @override
    async def update_data(self) -> PortainerSystemVersion:
        """Fetch the Portainer version and the latest available release."""
        return await self.portainer.portainer_system_version()
