"""The controller webhook that delivers Rings to Home Assistant.

On setup an HA webhook is registered and a controller endpoint pointed at
it (reusing ours if it survived a crash, so reloads never pile up
endpoints); on unload both go away again.
"""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from aiohttp.web import Request, Response
from homeassistant.components import webhook
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.network import NoURLAvailableError
from unifi_access_intercom import (
    RING_WEBHOOK_EVENTS,
    SIGNATURE_HEADER,
    DoorbellCompleted,
    DoorbellIncoming,
    UnifiAccessError,
    WebhookDelivery,
    WebhookEndpoint,
    parse_webhook,
    verify_signature,
)

from .const import CONF_WEBHOOK_ID, DOMAIN

if TYPE_CHECKING:
    from .coordinator import (
        UnifiAccessIntercomConfigEntry,
        UnifiAccessIntercomCoordinator,
    )

_LOGGER = logging.getLogger(__package__)

ENDPOINT_NAME: Final = "Home Assistant ({})"


class RingWebhook:
    """Own the HA webhook and its controller endpoint."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: UnifiAccessIntercomConfigEntry,
        coordinator: UnifiAccessIntercomCoordinator,
    ) -> None:
        """Set up nothing yet; ``async_start`` registers."""
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._webhook_id: str = entry.data.get(CONF_WEBHOOK_ID) or ""
        self._endpoint: WebhookEndpoint | None = None
        self._registered = False
        self._bad_signature_logged = False
        self.error: str | None = None

    @property
    def name(self) -> str:
        """The endpoint name on the controller, unique per config entry."""
        return ENDPOINT_NAME.format(self._entry.entry_id)

    async def async_start(self) -> bool:
        """Register both ends; on failure keep the reason in ``error``."""
        if not self._webhook_id:
            self._webhook_id = webhook.async_generate_id()
            self._hass.config_entries.async_update_entry(
                self._entry,
                data={**self._entry.data, CONF_WEBHOOK_ID: self._webhook_id},
            )
        webhook.async_register(
            self._hass,
            DOMAIN,
            "UniFi Access Intercom",
            self._webhook_id,
            self._async_handle,
            local_only=True,
            allowed_methods=["POST"],
        )
        self._registered = True
        try:
            url = webhook.async_generate_url(
                self._hass,
                self._webhook_id,
                allow_external=False,
                allow_ip=True,
                prefer_external=False,
            )
        except NoURLAvailableError:
            self.error = "no_url"
            return False
        try:
            self._endpoint = await self._async_register_endpoint(url)
        except UnifiAccessError as err:
            self.error = str(err)
            return False
        self.error = None
        return True

    async def _async_register_endpoint(self, url: str) -> WebhookEndpoint:
        client = self._coordinator.client
        ours = [e for e in await client.list_webhooks() if e.name == self.name]
        for extra in ours[1:]:
            await client.delete_webhook(extra.id)
        if not ours:
            return await client.create_webhook(self.name, url)
        endpoint = ours[0]
        if endpoint.endpoint != url or set(endpoint.events) != set(RING_WEBHOOK_EVENTS):
            updated = await client.update_webhook(endpoint.id, self.name, url)
            endpoint = WebhookEndpoint(
                updated.id,
                updated.name,
                updated.endpoint,
                updated.events,
                updated.secret or endpoint.secret,
            )
        return endpoint

    async def async_stop(self) -> None:
        """Unregister the HA webhook and delete the controller endpoint."""
        if self._registered:
            webhook.async_unregister(self._hass, self._webhook_id)
            self._registered = False
        if (endpoint := self._endpoint) is None:
            return
        self._endpoint = None
        try:
            await self._coordinator.client.delete_webhook(endpoint.id)
        except UnifiAccessError as err:
            _LOGGER.warning("Could not delete the controller webhook: %s", err)

    async def _async_handle(
        self, _hass: HomeAssistant, _webhook_id: str, request: Request
    ) -> Response:
        """Check, parse and hand on one delivery."""
        body = await request.read()
        endpoint = self._endpoint
        if endpoint is None or not endpoint.secret:
            return Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        if not verify_signature(
            endpoint.secret, request.headers.get(SIGNATURE_HEADER), body
        ):
            if self._coordinator.fallback is not None:
                self._coordinator.fallback.async_webhook_bad_signature()
            if not self._bad_signature_logged:
                self._bad_signature_logged = True
                _LOGGER.warning(
                    "Rejected a webhook delivery with a bad signature; "
                    "further ones are rejected silently"
                )
            return Response(status=HTTPStatus.UNAUTHORIZED)
        if self._coordinator.fallback is not None:
            self._coordinator.fallback.async_webhook_delivered()
        if (delivery := parse_webhook(body)) is not None:
            self._async_dispatch(delivery)
        return Response(status=HTTPStatus.OK)

    @callback
    def _async_dispatch(self, delivery: WebhookDelivery) -> None:
        coordinator = self._coordinator
        coordinator.async_set_firmware_from(delivery.data.get("device"))
        if isinstance(delivery, DoorbellIncoming):
            coordinator.async_handle_ring_start(delivery)
        elif isinstance(delivery, DoorbellCompleted) and delivery.request_id:
            coordinator.rings.async_outcome(delivery.request_id, delivery.outcome)
