## Rings: one doorbell per Call target plus one generic, pushed by webhook with the system log as fallback

Each **Call target** becomes its own HA device with an `event` entity (device_class `doorbell`), so HomeKit Bridge can expose one doorbell per Call target; the **Intercom** device additionally gets one generic doorbell `event` that fires for every **Ring** with the Call target as event data. Rings come from a webhook the integration registers on the controller (`access.doorbell.incoming` / `.completed`, pointing at an HA webhook): live tests on Access 4.3.26 showed it arrives in under 1 s for every Ring, including Rings only to **Intercom Viewers**, names the Call target (`directory_id`, `directory_name`) and reports the outcome (`reason_code` 105 missed, 400 answered). When the controller cannot reach HA, the integration falls back to polling the system log (`access.remotecall.request`, 6–8 s late; missed calls only after 60 s). The WebSocket carries no Ring event for Viewer-only Rings, so it is used for Door state and unlocks only.

### Considered Options

- **System log only** (this ADR's first version): no controller-side registration, but 6–8 s late; replaced after the webhook test in #9.
- **Webhook only**: less code, but no Rings at all where the controller can't reach HA.
- **WebSocket `access.remote_view`**: what the existing integrations use; misses every Viewer-only Ring.
- **Only the generic doorbell with the Call target as an attribute**: HomeKit would show a single doorbell for all Call targets.

### Consequences

The integration owns a webhook endpoint on the controller: it creates it on setup, verifies the `Signature` HMAC, re-creates it when the HA URL changes, and deletes it on unload. It checks the endpoint every hour and after each reconnect. A URL that delivered once is remembered, so the system log is polled every few seconds only while the webhook is unproven; afterwards it is read every 5 minutes and after each missed Ring, to notice a webhook that stopped delivering. The receiver must accept chunked bodies without `Content-Length`.
