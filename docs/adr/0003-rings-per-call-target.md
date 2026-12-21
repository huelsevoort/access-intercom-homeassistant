## Rings: one doorbell per Call target plus one generic, sourced from the system log

Each **Call target** becomes its own HA device with an `event` entity (device_class `doorbell`), so HomeKit Bridge can expose one doorbell per Call target; the **Intercom** device additionally gets one generic doorbell `event` that fires for every **Ring** with the Call target as event data. Live tests on Access 4.3.26 showed that a Ring rung only to **Intercom Viewers** sends no `access.remote_view` on the WebSocket; only the system log entry `access.remotecall.request` covers every Ring and names the Call target (`target.type == "directory"`), 2–9 s late. So the system log, polled, is the source of truth for Rings; `access.remote_view` / `.change` only add early signal and answer state when an app user is rung, and Door unlocks come instantly from `access.logs.add`.

### Considered Options

- **Only the generic doorbell with the Call target as an attribute**: simpler, but HomeKit would show a single doorbell for all Call targets.
- **WebSocket `access.remote_view` as the Ring source**: what the existing integrations do; misses every Viewer-only Ring.
- **Webhook `access.doorbell.incoming`**: possibly faster; not yet tested for Viewer-only Rings, and needs an endpoint the controller can reach (#9).
