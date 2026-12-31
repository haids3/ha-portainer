# Portainer Plus

A custom integration forked from Home Assistant's built-in
[Portainer](https://www.home-assistant.io/integrations/portainer) integration.
It adds:

- **Options to choose which Docker resources become devices.** Under
  **Settings > Devices & services > Portainer Plus > Configure** you can turn
  containers, stacks and volumes on or off. Endpoints are always added.
  Volumes are off by default. When volumes are off, the slow volume disk-usage
  request to Portainer is skipped too.
- **Automatic removal of stale devices.** When a container, stack, volume or
  endpoint is gone from Portainer, its device and entities are removed once it
  has been missing for the *stale device removal delay* (10 minutes by default).
  The delay keeps devices of containers that are briefly recreated, for example
  by an image update. Turning a type off removes its devices right away.
  You can turn the removal off with *Remove stale devices*; missing resources then stay
  unavailable until you delete their device yourself.
  Devices on an endpoint that is offline or timing out are kept.
- **Container update entities are hidden by default**, so container image
  updates don't fill the Overview's Maintenance section. They still check for
  new images and can install them. To show the ones you care about, select them
  under **Settings > Entities** and choose **Unhide**. The Portainer server
  update is always shown.
- **Updates work for containers that share another container's network**, such as
  `network_mode: service:tailscale` in a compose file. Portainer's own recreate
  fails for those, so they are rebuilt step by step instead. The old container is
  only removed once the new one runs, and is put back if anything fails.
- **Updating the container whose network is shared reconnects the others.** They
  would lose their network otherwise, so they are rebuilt from the image they
  already had. They are briefly down together. This is refused, without changing
  anything, when it would stop Portainer or Home Assistant: use
  `docker compose pull` and `docker compose up -d` for that stack. Only
  restarting the container whose network is shared still disconnects the others.
- **Failed actions show the reason** that Portainer or Docker gave.
- **Pruning gets up to 30 minutes.** Docker stops removing images as soon as the
  request is cut off, and the built-in integration does that after 10 seconds.
  Other buttons keep working in the meantime.
- **Updating a stack and recreating a container get their full 10 minutes.** The
  built-in integration cuts them off after 5.
- **A button to prune the build cache**, next to the ones for unused images and
  volumes on each endpoint. It clears all build cache that is not in use, so the
  next image you build on that server takes longer.

With all types turned on, everything else behaves like the built-in integration.

## Installing

With [HACS](https://hacs.xyz):

1. In HACS, open the menu and select **Custom repositories**.
2. Add `https://github.com/haids3/ha-portainer` with type **Integration**.
3. Download **Portainer Plus** and restart Home Assistant.
4. Add it under **Settings > Devices & services > Add integration > Portainer Plus**.

Manually: copy `custom_components/portainer_plus` into your Home Assistant
`config/custom_components/` folder and restart.

It needs a recent Home Assistant version that ships `pyportainer` 1.0.49 or newer.

It uses its own domain, so it can sit next to the built-in Portainer
integration. Remove the built-in Portainer entry first, or both will poll
Portainer and create duplicate entities (`sensor.x` and `sensor.x_2`).

## License

Based on the Portainer integration from
[Home Assistant Core](https://github.com/home-assistant/core), licensed under
the Apache License 2.0. See [LICENSE.md](LICENSE.md).

The images in `custom_components/portainer_plus/brand` are Portainer's logo,
taken from the [Home Assistant brands](https://github.com/home-assistant/brands)
repository. Portainer is a trademark of Portainer.io; this project is not
affiliated with or endorsed by Portainer.io.

## Development

Tests use
[pytest-homeassistant-custom-component](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component):

```bash
pip install -r requirements_test.txt
python -m pytest
```
