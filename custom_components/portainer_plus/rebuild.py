"""Rebuild containers that share the network of another container.

Portainer's own recreate copies the whole config of the old container. Once a
container joined another container's network, that config holds the hostname of
the other container and the ports its own image exposes, and Docker refuses to
create a container with either of them in that network mode.

A container also joins that network by the ID of the other container, so it loses
its network when the other one is recreated or even restarted.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import timedelta
import logging
import re
from typing import Any

from pyportainer import Portainer, PortainerAuthenticationError, PortainerError
from pyportainer.exceptions import PortainerNotFoundError
from pyportainer.models.docker_inspect import DockerInspect

from .util import error_reason

_LOGGER = logging.getLogger(__name__)

NETWORK_MODE_CONTAINER = "container:"
# Filled in by Docker itself, but refused or meaningless when joining the network
# of another container. Options a user set, like port bindings or DNS servers, were
# already refused when the old container was created, so it cannot have them.
DROPPED_CONFIG = ("Hostname", "Domainname", "ExposedPorts")
# Portainer, its agent and Home Assistant do the work, so they can't be stopped for it
NEEDED_IMAGES = re.compile(r"portainer/(portainer|agent)|home-?assistant([:@]|$)")
NEEDED_LABELS = ("io.portainer.server", "io.portainer.agent")
# Seconds a new container must stay up to count as running
START_CHECK_DELAY = 5
# Times to check for that, when Portainer recreated the container
START_CHECK_ATTEMPTS = 24


class SharedNetworkUnavailableError(Exception):
    """The container whose network is shared is gone or not running."""


class ContainerNeededError(Exception):
    """The work would stop a container that it cannot do without."""


class ContainerAutoRemovedError(Exception):
    """The work would stop a container that Docker removes once it stops."""


class ContainerRebuildError(Exception):
    """A rebuild failed, after which the old container was put back if possible."""

    def __init__(self, error: Exception, restore_error: Exception | None) -> None:
        """Initialize, with the error of putting the old container back, if any."""
        super().__init__(str(error))
        self.error = error
        self.restore_error = restore_error


class NetworkContainerDownError(Exception):
    """A recreated container isn't running, so others lost its network."""

    def __init__(self, containers: list[str], error: Exception | None) -> None:
        """Initialize, with the names of the others and the error, if any."""
        super().__init__(str(error))
        self.containers = containers
        self.error = error


class ReconnectError(Exception):
    """Containers could not be connected to the network of a recreated one again."""

    def __init__(self, failures: dict[str, str], error: Exception | None) -> None:
        """Initialize, with the reason by name, and the error of the recreate."""
        super().__init__(str(failures))
        self.failures = failures
        self.error = error


def shares_container_network(inspect: DockerInspect) -> bool:
    """Return if a container uses the network of another container."""
    network_mode = inspect.host_config.network_mode if inspect.host_config else None
    return bool(network_mode and network_mode.startswith(NETWORK_MODE_CONTAINER))


def container_name(inspect: dict[str, Any]) -> str:
    """Return the name of a container."""
    return inspect["Name"].removeprefix("/")


def temporary_names(name: str) -> tuple[str, str]:
    """Return the names the old and the new container have during a rebuild."""
    return f"{name}-old", f"{name}-new"


def _network_container_id(inspect: dict[str, Any]) -> str:
    """Return the ID of the container whose network a container uses."""
    return inspect["HostConfig"]["NetworkMode"].removeprefix(NETWORK_MODE_CONTAINER)


def _check_replaceable(inspect: dict[str, Any]) -> None:
    """Raise if stopping a container would do more harm than the work is worth."""
    config = inspect["Config"]
    if NEEDED_IMAGES.search(config["Image"]) or any(
        label in (config.get("Labels") or {}) for label in NEEDED_LABELS
    ):
        raise ContainerNeededError(container_name(inspect))
    if inspect["HostConfig"].get("AutoRemove"):
        raise ContainerAutoRemovedError(container_name(inspect))


def _host_config_with_volumes(inspect: dict[str, Any]) -> dict[str, Any]:
    """Return the host config, with the volumes Docker named itself added to it.

    Those are only known from the mounts. Without them in the host config, the new
    container would start with new, empty volumes.
    """
    host_config = dict(inspect["HostConfig"])
    binds = host_config.get("Binds") or []
    mounts = [
        mount
        for mount in host_config.get("Mounts") or []
        if mount["Type"] != "volume" or mount.get("Source")
    ]
    configured = {
        path.rstrip("/")
        for path in (
            *(bind.split(":")[1] for bind in binds if ":" in bind),
            *(mount["Target"] for mount in mounts),
        )
    }
    host_config["Binds"] = binds + [
        f"{mount['Name']}:{mount['Destination']}{'' if mount['RW'] else ':ro'}"
        for mount in inspect.get("Mounts") or []
        if mount["Type"] == "volume"
        and mount["Destination"].rstrip("/") not in configured
    ]
    if mounts or host_config.get("Mounts"):
        host_config["Mounts"] = mounts
    return host_config


class ContainerRebuilder:
    """Rebuild containers on an endpoint, through Portainer's Docker API."""

    def __init__(
        self, portainer: Portainer, endpoint_id: int, timeout: timedelta
    ) -> None:
        """Initialize, with the time each request may take."""
        self._portainer = portainer
        self._endpoint_id = endpoint_id
        self._timeout = timeout.total_seconds()

    async def _request(self, path: str, method: str = "POST", **kwargs: Any) -> Any:
        """Send a request about containers.

        Pyportainer cannot rename containers, and gives up on stopping one after the
        10 seconds that Docker already gives a container to stop by itself.
        """
        return await self._portainer._request(  # noqa: SLF001
            f"endpoints/{self._endpoint_id}/docker/containers/{path}",
            method=method,
            timeout=self._timeout,
            **kwargs,
        )

    async def _inspect(self, container: str) -> dict[str, Any]:
        """Return all details of a container, by its ID or name."""
        return await self._request(f"{container}/json", "GET")

    async def _start(self, container_id: str) -> None:
        """Start a container, and check that it stays up."""
        await self._request(f"{container_id}/start", json_body={})
        await asyncio.sleep(START_CHECK_DELAY)
        state = (await self._inspect(container_id))["State"]
        if state["Restarting"] or (not state["Running"] and state["ExitCode"]):
            msg = f"The new container stopped with exit code {state['ExitCode']}"
            raise PortainerError(msg)

    async def _create_copy(
        self, inspect: dict[str, Any], network_id: str | None = None
    ) -> str:
        """Create a copy of a container under its temporary name, and return its ID.

        Join the network of another container than the old one did if given.
        """
        host_config = _host_config_with_volumes(inspect)
        if network_id is not None:
            host_config["NetworkMode"] = f"{NETWORK_MODE_CONTAINER}{network_id}"
        created = await self._request(
            "create",
            params={"name": temporary_names(container_name(inspect))[1]},
            json_body={
                **{
                    key: value
                    for key, value in inspect["Config"].items()
                    if key not in DROPPED_CONFIG
                },
                "HostConfig": host_config,
            },
        )
        return created["Id"]

    async def _remove_old(self, container_id: str, name: str) -> None:
        """Remove the old container, which isn't needed any more."""
        try:
            await self._request(container_id, "DELETE", params={"force": "true"})
        except PortainerError as err:
            _LOGGER.warning(
                "%s was rebuilt, but its old container %s could not be removed: %s",
                name,
                temporary_names(name)[0],
                err,
            )

    async def async_check_replaceable(self, container_id: str) -> None:
        """Raise if a container cannot be rebuilt."""
        _check_replaceable(await self._inspect(container_id))

    async def async_rebuild(self, container_id: str) -> None:
        """Replace a container by a new one, made from the current image of its name.

        The new container is created next to the old one first, so the old one keeps
        running if Docker refuses that. The old one is only removed once the new one
        runs, and is put back when anything fails before that.
        """
        inspect = await self._inspect(container_id)
        _check_replaceable(inspect)
        name = container_name(inspect)

        # Once stopped, not even the old one could start again without that network
        try:
            network_container = await self._inspect(_network_container_id(inspect))
        except PortainerNotFoundError as err:
            raise SharedNetworkUnavailableError(name) from err
        if not network_container["State"]["Running"]:
            raise SharedNetworkUnavailableError(name)

        new_id = await self._create_copy(inspect)
        try:
            await self._request(f"{container_id}/stop")
            await self._request(
                f"{container_id}/rename", params={"name": temporary_names(name)[0]}
            )
            await self._request(f"{new_id}/rename", params={"name": name})
            await self._start(new_id)
        except Exception as err:
            raise ContainerRebuildError(
                err, await self._put_back(inspect, new_id)
            ) from err
        await self._remove_old(container_id, name)

    async def _put_back(self, inspect: dict[str, Any], new_id: str) -> Exception | None:
        """Put the old container back, trying every step, and return the last error."""
        container_id = inspect["Id"]
        name = container_name(inspect)

        async def rename_back() -> None:
            if (await self._inspect(container_id))["Name"] != inspect["Name"]:
                await self._request(f"{container_id}/rename", params={"name": name})

        steps: list[Awaitable[Any]] = [
            self._request(new_id, "DELETE", params={"force": "true"}),
            rename_back(),
        ]
        if inspect["State"]["Running"]:
            steps.append(self._request(f"{container_id}/start", json_body={}))
        error: Exception | None = None
        for step in steps:
            try:
                await step
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Failed to put %s back: %s", name, err)
                error = err
        return error

    async def async_network_users(self, container_id: str) -> list[list[dict[str, Any]]]:
        """Return the containers that lose their network when another is recreated.

        They come in groups, as a container can use the network of one that uses the
        network of yet another. Each group uses the network of the previous one.
        """
        containers = await self._request("json", "GET", params={"all": "1"})
        groups: list[list[dict[str, Any]]] = []
        network_ids = {container_id}
        while group := [
            await self._inspect(container["Id"])
            for container in containers
            if (container.get("HostConfig") or {})
            .get("NetworkMode", "")
            .removeprefix(NETWORK_MODE_CONTAINER)
            in network_ids
        ]:
            groups.append(group)
            network_ids = {container["Id"] for container in group}
        for container in _flatten(groups):
            _check_replaceable(container)
        return groups

    async def async_recreate_network_container(
        self,
        container_id: str,
        network_users: list[list[dict[str, Any]]],
        recreate: Callable[[], Awaitable[None]],
    ) -> None:
        """Recreate a container, then connect the others to its network again."""
        before = await self._inspect(container_id)
        error: Exception | None = None
        try:
            await recreate()
        except PortainerAuthenticationError:
            raise
        except Exception as err:  # noqa: BLE001
            # The recreate can have stopped the container before it failed, or have
            # succeeded when only the connection to Portainer was lost
            error = err

        after = await self._async_wait_until_settled(before)
        if after is None:
            raise NetworkContainerDownError(
                [container_name(user) for user in _flatten(network_users)], error
            ) from error

        failures: dict[str, str] = {}
        if after["Id"] != container_id:
            error = None
            failures = await self._reconnect(network_users, container_id, after["Id"])
        elif after["State"]["StartedAt"] != before["State"]["StartedAt"]:
            failures = await self._restart(network_users)
        if failures:
            raise ReconnectError(failures, error) from error
        if error is not None:
            raise error

    async def _async_wait_until_settled(
        self, before: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Return a container once it stays up after a recreate, or None if it doesn't.

        It also counts when the recreate failed without touching it.
        """

        def summarize(inspect: dict[str, Any]) -> tuple[Any, ...]:
            state = inspect["State"]
            return inspect["Id"], state["StartedAt"], state["Running"]

        previous: tuple[Any, ...] | None = None
        for attempt in range(START_CHECK_ATTEMPTS):
            if attempt:
                await asyncio.sleep(START_CHECK_DELAY)
            try:
                current = await self._inspect(container_name(before))
            except PortainerError as err:
                # Portainer can be reached through the container that was recreated
                _LOGGER.debug("Failed to look for the new container: %s", err)
                previous = None
                continue
            summary = summarize(current)
            if (
                summary == previous
                and not current["State"]["Restarting"]
                and (current["State"]["Running"] or summary == summarize(before))
            ):
                return current
            previous = summary
        return None

    async def _restart(self, groups: list[list[dict[str, Any]]]) -> dict[str, str]:
        """Restart containers, so they join the network of a restarted one again."""

        async def restart(container: dict[str, Any]) -> None:
            await self._request(f"{container['Id']}/restart")

        failures: dict[str, str] = {}
        for group in groups:
            await _gather_failures(
                failures,
                restart,
                (user for user in group if user["State"]["Running"]),
            )
        return failures

    async def _reconnect(
        self, groups: list[list[dict[str, Any]]], old_network_id: str, network_id: str
    ) -> dict[str, str]:
        """Rebuild containers to join the network of a recreated one, by its new ID.

        Return why containers could not be, by name. As the network of the old ones
        is gone, a new one is kept under its name even if it fails to start.
        """
        failures: dict[str, str] = {}
        new_ids = {old_network_id: network_id}

        # One at a time, as this can briefly move the tag of an image
        for user in _flatten(groups):
            if (new_network_id := new_ids.get(_network_container_id(user))) is None:
                failures[container_name(user)] = "it uses the network of another of them"
                continue
            try:
                async with self._original_image(user):
                    new_ids[user["Id"]] = await self._create_copy(user, new_network_id)
            except Exception as err:  # noqa: BLE001
                failures[container_name(user)] = error_reason(err)

        async def replace(user: dict[str, Any]) -> None:
            name = container_name(user)
            new_id = new_ids[user["Id"]]
            try:
                await self._request(f"{user['Id']}/stop")
                await self._request(
                    f"{user['Id']}/rename", params={"name": temporary_names(name)[0]}
                )
                await self._request(f"{new_id}/rename", params={"name": name})
            except Exception:
                await self._put_back({**user, "State": {"Running": False}}, new_id)
                raise
            await self._remove_old(user["Id"], name)
            if user["State"]["Running"]:
                await self._start(new_id)

        for group in groups:
            await _gather_failures(
                failures, replace, (user for user in group if user["Id"] in new_ids)
            )
        return failures

    @asynccontextmanager
    async def _original_image(self, inspect: dict[str, Any]) -> AsyncGenerator[None]:
        """Let the image name of a container mean the image it was made from.

        The name can belong to a newer image that was pulled since, which reconnecting
        a container shouldn't update it to. Creating it from the ID of its image would
        lose the name, which is needed to find updates later.
        """
        name: str = inspect["Config"]["Image"]
        original: str = inspect["Image"]
        current = await self._image_id(name)
        if current == original or "@" in name:
            yield
            return
        await self._tag_image(original, name)
        try:
            yield
        finally:
            if current is not None:
                try:
                    await self._tag_image(current, name)
                except PortainerError as err:
                    _LOGGER.warning(
                        "%s still means the older image that %s uses: %s",
                        name,
                        container_name(inspect),
                        err,
                    )

    async def _image_id(self, name: str) -> str | None:
        """Return the ID of the image with a name, if there is one."""
        try:
            image = await self._portainer._request(  # noqa: SLF001
                f"endpoints/{self._endpoint_id}/docker/images/{name}/json",
                timeout=self._timeout,
            )
        except PortainerNotFoundError:
            return None
        return image["Id"]

    async def _tag_image(self, image_id: str, name: str) -> None:
        """Give a name to an image, which takes it from the image that has it now."""
        repository, separator, tag = name.rpartition(":")
        if not separator or "/" in tag:
            repository, tag = name, "latest"
        # Docker answers without a body, which pyportainer's other requests refuse
        response, _ = await self._portainer._open_stream(  # noqa: SLF001
            f"endpoints/{self._endpoint_id}/docker/images/{image_id}/tag",
            method="POST",
            params={"repo": repository, "tag": tag},
        )
        response.release()


def _flatten(groups: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Return the containers of all groups."""
    return [container for group in groups for container in group]


async def _gather_failures(
    failures: dict[str, str],
    action: Callable[[dict[str, Any]], Awaitable[None]],
    containers: Iterable[dict[str, Any]],
) -> None:
    """Do something with containers at the same time, and add why it failed for any."""
    containers = list(containers)
    results = await asyncio.gather(
        *(action(container) for container in containers), return_exceptions=True
    )
    for container, result in zip(containers, results, strict=True):
        if isinstance(result, Exception):
            failures[container_name(container)] = error_reason(result)
        elif isinstance(result, BaseException):
            raise result
