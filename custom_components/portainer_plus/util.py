"""Utility functions for the Portainer integration."""

from aiohttp import ClientError, ClientResponse, ClientResponseError
from pyportainer.models.docker import DockerContainer
from pyportainer.models.docker_inspect import DockerInspect


def sanitize_container_name(container_name: str) -> str:
    """Sanitize to get a proper container name."""
    return container_name.replace("/", " ").strip()


def image_reference(container: DockerContainer, inspect: DockerInspect) -> str | None:
    """Return the image name a container was created from, for registry lookups.

    Docker reports a container's image as a bare ID once its tag has moved to
    another image, for example when a newer image was pulled but the container
    not recreated. The name it was created with is still in its config.
    """
    for image in (container.image, inspect.config.image if inspect.config else None):
        if image and not image.startswith("sha256:"):
            return image
    return container.image


def with_tag(image: str) -> str:
    """Return an image name with the tag Docker assumes when it has none.

    Docker's command line adds "latest", but its API pulls every tag of the image
    instead, which can be hundreds of images.
    """
    if "@" in image or ":" in image.rpartition("/")[2]:
        return image
    return f"{image}:latest"


async def async_raise_for_status(response: ClientResponse) -> None:
    """Raise for a failed request, with the reason Portainer or Docker gave.

    Pyportainer only keeps the HTTP status, such as "Internal Server Error".
    """
    if response.ok:
        return
    message = response.reason or f"HTTP {response.status}"
    try:
        body = await response.json(content_type=None)
    except (ClientError, ValueError):
        body = None
    if isinstance(body, dict):
        # Portainer adds details to its own errors, Docker only sends a message
        message = (
            ": ".join(
                str(body[key]) for key in ("message", "details") if body.get(key)
            )
            or message
        )
    raise ClientResponseError(
        response.request_info,
        response.history,
        status=response.status,
        message=message,
        headers=response.headers,
    )


def error_reason(error: Exception) -> str:
    """Return why a request failed, without the request pyportainer adds to it."""
    cause = error.__cause__
    return cause.message if isinstance(cause, ClientResponseError) else str(error)
