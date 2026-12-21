# Automations

This page has examples to copy: Rings, lock rules, guests and access events. [Back to the README](../README.md).

To use an example that starts with `alias` and `triggers`, open **Settings > Automations & scenes**, create an automation, choose **Edit in YAML** in the menu and paste it. Examples that start with `action` are single actions. You can add them to an automation or a script, or try them under **Settings > Tools > Actions**.

The names in the examples are placeholders. Yours depend on the names of your devices. You find them on the device pages under **Settings > Devices & services > UniFi Access Intercom**:

| Name in the examples | What it is |
| --- | --- |
| `event.front_door_doorbell` | Doorbell of the Intercom, fires for every Ring |
| `event.flat_2` | Doorbell of the Call target "Flat 2" |
| `event.front_door_access` | Access event of the Door |
| `image.front_door_front_door_thumbnail` | Latest picture taken at the Door |
| `lock.front_door` | Lock of the Door |
| `select.front_door_lock_rule` | Lock rule of the Door |
| `notify.mobile_app_phone` | Your phone with the Home Assistant app |

## Get a notification and open the Door

Sends the latest picture of the Door with an *Open* button. The button works for two minutes.

```yaml
alias: Someone rings at flat 2
mode: restart
triggers:
  - trigger: doorbell.rang
    target:
      entity_id: event.flat_2
actions:
  - action: notify.mobile_app_phone
    data:
      message: Someone is at the door
      data:
        image: /api/image_proxy/image.front_door_front_door_thumbnail
        actions:
          - action: UNLOCK_FRONT_DOOR
            title: Open
  - wait_for_trigger:
      - trigger: event
        event_type: mobile_app_notification_action
        event_data:
          action: UNLOCK_FRONT_DOOR
    timeout: "00:02:00"
    continue_on_timeout: false
  - action: lock.unlock
    target:
      entity_id: lock.front_door
```

The picture is the latest one UniFi Access has announced. If your phone shows the one before it, add a delay of a second before the notification.

## Flash a light only in the flat that was rung

```yaml
alias: Flash the hall light in flat 2
triggers:
  - trigger: doorbell.rang
    target:
      entity_id: event.flat_2
actions:
  - action: light.turn_on
    target:
      entity_id: light.flat_2_hall
    data:
      flash: long
```

## Tell me about a missed Ring

```yaml
alias: Missed Ring
triggers:
  - trigger: event.received
    target:
      entity_id: event.front_door_doorbell
    options:
      event_type: missed
actions:
  - action: notify.mobile_app_phone
    data:
      message: "Missed Ring at {{ trigger.to_state.attributes.call_target_name }}"
```

## Lock at night, follow the schedule by day

```yaml
alias: Keep the front door locked at night
triggers:
  - trigger: time
    at: "22:00:00"
    id: keep_lock
  - trigger: time
    at: "07:00:00"
    id: schedule
actions:
  - action: select.select_option
    target:
      entity_id: select.front_door_lock_rule
    data:
      option: "{{ trigger.id }}"
```

The options are `schedule`, `keep_unlock`, `keep_lock` and `lock_now`.

## Keep the Door unlocked for 30 minutes

```yaml
action: unifi_access_intercom.set_lock_rule
target:
  entity_id: select.front_door_lock_rule
data:
  rule: custom
  interval: 30
```

All rules are listed under [Door](door.md#the-action-set_lock_rule).

## Send a PIN to a guest

A script. Open **Settings > Automations & scenes > Scripts**, create one, choose **Edit in YAML** and paste:

```yaml
alias: PIN for a guest
sequence:
  - action: unifi_access_intercom.create_visitor
    data:
      door: "{{ device_id('lock.front_door') }}"
      first_name: Alex
      last_name: Guest
      end: "{{ (now() + timedelta(days=2)).isoformat() }}"
    response_variable: visitor
  - action: notify.mobile_app_phone
    data:
      message: "PIN for the front door: {{ visitor.pin }}"
```

All fields are listed under [Visitors](visitors.md#create-a-visitor).

## Log how the Door was opened

Writes the method to the activity log of Home Assistant, without a name.

```yaml
alias: Log how the front door was opened
triggers:
  - trigger: event.received
    target:
      entity_id: event.front_door_access
    options:
      event_type:
        - viewer
        - app
        - remote
        - pin
        - nfc
        - touch_pass
        - qr
        - face
        - other
conditions:
  - condition: template
    value_template: "{{ trigger.to_state.attributes.result == 'granted' }}"
actions:
  - action: logbook.log
    data:
      name: Front door
      message: "opened by {{ trigger.to_state.attributes.event_type }}"
      entity_id: lock.front_door
```

## Why `doorbell.rang` and not a state trigger

After a lost connection the doorbell entities come back with their last event. A plain state trigger takes that for a new Ring if the last event was `ring`. The triggers `doorbell.rang` and `event.received` do not.
