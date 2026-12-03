"""Constants for the Portainer integration."""

from pyportainer import DockerContainerState

DOMAIN = "portainer_plus"
DEFAULT_NAME = "Portainer"

API_MAX_RETRIES = 3

CONF_ADD_CONTAINERS = "add_containers"
CONF_ADD_STACKS = "add_stacks"
CONF_ADD_VOLUMES = "add_volumes"
CONF_REMOVE_STALE_DEVICES = "remove_stale_devices"
CONF_STALE_DEVICE_GRACE = "stale_device_grace"

DEFAULT_ADD_CONTAINERS = True
DEFAULT_ADD_STACKS = True
DEFAULT_ADD_VOLUMES = False
DEFAULT_REMOVE_STALE_DEVICES = True
# Minutes a container/stack/volume can be gone before its device is removed, so a
# recreated container (e.g. an image update) keeps its device and entities
DEFAULT_STALE_DEVICE_GRACE = 10

CONTAINER_STATE_ACTIONS: dict[str, DockerContainerState | None] = {
    "start": DockerContainerState.RUNNING,
    "stop": DockerContainerState.EXITED,
    "die": DockerContainerState.EXITED,
    "kill": None,
    "pause": DockerContainerState.PAUSED,
    "unpause": DockerContainerState.RUNNING,
    "restart": DockerContainerState.RUNNING,
    "oom": None,
    "update": None,
}

HEALTH_STATUS_VALUES = ("healthy", "unhealthy", "starting")

CONTAINER_STATE_EVENT_TYPES: tuple[str, ...] = tuple(
    sorted(CONTAINER_STATE_ACTIONS)
) + tuple(f"health_status_{value}" for value in HEALTH_STATUS_VALUES)
