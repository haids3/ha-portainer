"""Utility functions for the Portainer integration."""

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
