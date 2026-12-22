"""The controller webhook that delivers Rings to Home Assistant.

On setup an HA webhook is registered and a controller endpoint pointed at
it (reusing ours if it survived a crash, so reloads never pile up
endpoints); on unload both go away again. In between the endpoint is looked
after: a failed registration is tried again, and every hour and after each
reconnect the endpoint is checked, because someone may have deleted it, the
controller may have been restored, or Home Assistant's address changed.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from aiohttp.web import Request, Response
from homeassistant.components import webhook
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.util import dt as dt_util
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
# Pause before trying a failed registration again, doubled up to the maximum.
RETRY_MIN_S: Final = 30
RETRY_MAX_S: Final = 1800
# An endpoint is replaced (new secret) at most this often.
RENEW_PAUSE_S: Final = 3600


def _sent_at(header: str) -> datetime:
    """Return the controller's time in a ``Signature`` header that was accepted."""
    parts = dict(part.strip().partition("=")[::2] for part in header.split(","))
    return datetime.fromtimestamp(int(parts["t"]), UTC)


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
        self._lock = asyncio.Lock()
        self._retry: CALLBACK_TYPE | None = None
        self._failures = 0
        self._renewed_at: float | None = None
        self._stopped = False
        self.error: str | None = None
        # For diagnostics.
        self.deliveries = 0
        self.events: Counter[str] = Counter()
        self.rejected = 0
        self.last_delivery: datetime | None = None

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
        return await self.async_ensure()

    async def async_ensure(self, *, renew: bool = False) -> bool:
        """Make the controller deliver to Home Assistant; return whether it does.

        ``renew`` replaces the endpoint, for when it is there but its
        deliveries do not arrive or carry another signature. A failure is
        tried again by itself.
        """
        async with self._lock:
            if self._stopped:
                return False
            if self._retry is not None:
                self._retry()
                self._retry = None
            try:
                url = webhook.async_generate_url(
                    self._hass,
                    self._webhook_id,
                    allow_external=False,
                    allow_ip=True,
                    prefer_external=False,
                )
                endpoint = await self._async_register_endpoint(url, renew=renew)
            except NoURLAvailableError:
                self._failed("no_url")
                return False
            except UnifiAccessError as err:
                self._failed(str(err))
                return False
            self._succeeded(endpoint, url)
            return True

    @callback
    def async_renew(self) -> None:
        """Replace the endpoint in the background, at most once an hour."""
        now = self._hass.loop.time()
        if self._renewed_at is not None and now - self._renewed_at < RENEW_PAUSE_S:
            return
        self._renewed_at = now
        self._entry.async_create_background_task(
            self._hass, self.async_ensure(renew=True), "unifi_access_intercom webhook"
        )

    @callback
    def _failed(self, error: str) -> None:
        self.error = error
        if self._stopped:
            return
        coordinator = self._coordinator
        if self._failures == 0:
            _LOGGER.log(
                logging.WARNING if self._endpoint is None else logging.DEBUG,
                "Could not register the Ring webhook on the controller, "
                "trying again: %s",
                error,
            )
            coordinator.journal.add("webhook", "could not register or check it")
        if self._endpoint is None and coordinator.fallback is not None:
            coordinator.fallback.async_registration_failed(error)
        delay = min(RETRY_MIN_S * 2 ** min(self._failures, 10), RETRY_MAX_S)
        self._failures += 1
        self._retry = async_call_later(
            self._hass, delay, HassJob(self._async_retry, cancel_on_shutdown=True)
        )

    async def _async_retry(self, _now: datetime) -> None:
        self._retry = None
        await self.async_ensure()

    @callback
    def _succeeded(self, endpoint: WebhookEndpoint, url: str) -> None:
        coordinator = self._coordinator
        old, self._endpoint = self._endpoint, endpoint
        if old is None and self._failures:
            _LOGGER.info("The Ring webhook is registered on the controller now")
        self.error = None
        self._failures = 0
        if old is None or (old.id, old.secret) != (endpoint.id, endpoint.secret):
            self._bad_signature_logged = False
            coordinator.journal.add("webhook", "registered on the controller")
        if coordinator.fallback is not None:
            coordinator.fallback.async_registered(url)

    async def _async_register_endpoint(
        self, url: str, *, renew: bool
    ) -> WebhookEndpoint:
        client = self._coordinator.client
        ours = [e for e in await client.list_webhooks() if e.name == self.name]
        current = self._endpoint
        # Ours first: the listing may leave the secret out, we still know it.
        ours.sort(key=lambda e: current is None or e.id != current.id)
        endpoint = ours[0] if ours else None
        secret = endpoint.secret if endpoint else None
        if endpoint and current and endpoint.id == current.id:
            secret = secret or current.secret
        if renew or not secret:
            # Deliveries cannot be checked without the secret, and only a new
            # endpoint is sure to come with one.
            endpoint = None
        for extra in ours[1:] if endpoint is not None else ours:
            await client.delete_webhook(extra.id)
            if current is not None and extra.id == current.id:
                self._endpoint = None
        if endpoint is None:
            return await client.create_webhook(self.name, url)
        if endpoint.endpoint != url or set(endpoint.events) != set(RING_WEBHOOK_EVENTS):
            endpoint = await client.update_webhook(endpoint.id, self.name, url)
        return replace(endpoint, secret=endpoint.secret or secret)

    async def async_stop(self) -> None:
        """Unregister the HA webhook and delete the controller endpoint."""
        self._stopped = True
        if self._retry is not None:
            self._retry()
            self._retry = None
        if self._registered:
            webhook.async_unregister(self._hass, self._webhook_id)
            self._registered = False
        async with self._lock:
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
        signature = request.headers.get(SIGNATURE_HEADER)
        if signature is None or not verify_signature(endpoint.secret, signature, body):
            self._reject()
            return Response(status=HTTPStatus.UNAUTHORIZED)
        self.deliveries += 1
        self.last_delivery = dt_util.utcnow()
        if self._coordinator.fallback is not None:
            self._coordinator.fallback.async_webhook_delivered()
        if (delivery := parse_webhook(body)) is not None:
            self.events[delivery.name] += 1
            self._async_dispatch(delivery, _sent_at(signature))
        return Response(status=HTTPStatus.OK)

    @callback
    def _reject(self) -> None:
        """Note a delivery with a wrong signature and get a fresh secret."""
        self.rejected += 1
        if self._coordinator.fallback is not None:
            self._coordinator.fallback.async_webhook_bad_signature()
        if not self._bad_signature_logged:
            self._bad_signature_logged = True
            self._coordinator.journal.add(
                "webhook", "refused a wrongly signed delivery"
            )
            _LOGGER.warning(
                "Rejected a webhook delivery with a bad signature; "
                "further ones are rejected silently"
            )
        self.async_renew()

    @callback
    def _async_dispatch(self, delivery: WebhookDelivery, sent_at: datetime) -> None:
        coordinator = self._coordinator
        coordinator.async_set_firmware_from(delivery.data.get("device"))
        if isinstance(delivery, DoorbellIncoming):
            coordinator.async_handle_ring_start(delivery, sent_at)
        elif isinstance(delivery, DoorbellCompleted):
            # The code tells apart the endings no event is fired for.
            text = f"{delivery.outcome.value} (code {delivery.reason_code})"
            if not coordinator.rings.async_outcome(
                delivery.request_id or "", delivery.outcome
            ):
                text += ", no event"
            coordinator.journal.add("ring", text)
