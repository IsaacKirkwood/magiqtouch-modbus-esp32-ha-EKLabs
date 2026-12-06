# Home Assistant Integration for the MagiqTouch Modbus ESP32 Interface

## Hardware requirements

An ESP32 controller exposing the MagiqTouch Modbus HTTP API. The original interface project is [mrhteriyaki/magiqtouch-modbus-esp32](https://github.com/mrhteriyaki/magiqtouch-modbus-esp32). This fork also supports controllers reporting `controller_protocol: "magiqcool"` and a `magiqcool_override` status field.

## Installation

Add **this fork** as a custom integration repository in HACS: [IsaacKirkwood/magiqtouch-modbus-esp32-ha-EKLabs](https://github.com/IsaacKirkwood/magiqtouch-modbus-esp32-ha-EKLabs). Install the latest release and restart Home Assistant. For a manual installation, copy `custom_components/magiqtouch_modbus` into your Home Assistant `custom_components` directory and restart Home Assistant.


## Configuration

![config](Images/config.PNG)  

1. Set the base URL of the HVAC ESP32 module, for example `http://192.168.20.112`. The integration reads status from this URL and sends commands to `/command`; do not add `/status` to the URL.
2. Set your zone count.  
3. Tick Evap / Heater modules for your supported setup.  

Home Assistant must be able to reach the ESP32 over the network. The computer running your browser does not need to be on the same VLAN as the ESP32.

### MagIQcool control source

For a MagIQcool controller, the integration adds a **Control source** selector:

- **Wall controller** leaves HVAC control with the wall panel. Zone climate commands from this integration are rejected while this option is selected.
- **Home Assistant** enables HVAC commands from the Zone climate entities.

The selector displays the `magiqcool_override` value reported by the ESP32. MagIQcool firmware can switch back to Home Assistant control when it receives an HVAC command, even `power=off`. Version 1.1.6 prevents climate commands from this integration from reclaiming control after **Wall controller** is selected. Other software sending commands directly to the ESP32 may still change its control source.

### Zone climate controls

Zone 1 supports power, fan, and cooler modes when the configured hardware provides them. Version 1.1.5 keeps numeric fan speeds available while the unit is off, sends commands as plain text, and reports failed commands to Home Assistant. Version 1.1.6 uses MagIQcool requested power and operating state to show **Off** when the unit is idle; the ESP32 may still report `system_power: 1` in that state. Commands refresh the integration's status after they are sent.

Version 1.1.8 queues commands through brief network outages instead of failing a climate service call immediately. Useful MagIQcool fields include `magiqcool_override`, `magiqcool_requested_power`, `magiqcool_requested_fan_speed`, `magiqcool_operating_state`, and `hvac_link_healthy`. A successful HTTP response means the ESP32 accepted the command; compare the requested values with the reported fan speed and operating state to confirm that the HVAC unit applied it.

### Intermittent connections and pending commands (v1.1.8)

Ask for cooling and fan speed 5 once. HA remembers the latest value for each setting for up to ten minutes, polls for the board, and retries unconfirmed commands. A new fan speed replaces the old one; repeating the same pending request does not reset its deadline. Mode and fan settings are sent before power-on. A later status response must match the request before it leaves the queue; HTTP 200 alone does not count as confirmation. Physical preparation/cooling remains whatever the plant reports.

All status, command and ownership requests use one serialized connection path. After communication errors, HA waits at least 15 seconds before another attempt; healthy polling remains every five seconds. Temporary errors are debug messages, with an outage warning only after ten minutes. Invalid commands and expired requests still produce warnings. Last-known state stays available for ten minutes rather than disappearing after a handful of missed polls. After that the entity becomes unavailable until a valid response arrives.

Climate and control-source attributes show `controller_connection`, `status_age_seconds`, `pending_commands`, `command_status`, and `last_communication_error`. Treat old state as last-known, not live confirmation. Pending requests are in memory and do not survive an HA restart/reload.

Selecting **Wall controller** cancels pending climate requests immediately, even while offline; the ownership change itself is queued. Retries do not silently take ownership from a board reporting wall control, including its reboot/heartbeat fallback. Such requests pause with `waiting_for_wall_control_release` until **Home Assistant** control is explicitly selected (or they expire). Firmware's independent five-minute heartbeat fallback still applies; the ten-minute HA grace does not disable it.

### Recent fixes

### Physical feedback for thermal learning (v1.1.9)

Climate and control-source attributes now expose `controller_preparing`,
`controller_cooling_active`, `controller_operating_state` and `hvac_link_healthy`
when the firmware supplies them. Requested Cool mode is separate from physical
cooling feedback. RoomMind v0.8.30 uses these fields to exclude pad preparation,
unhealthy links, queued commands and cached offline status from thermal learning.
This update does not change the ten-minute retry policy or firmware ownership
fallback. No ESP32 firmware flash is required.

### Home Assistant heartbeat (v1.1.7)

When firmware advertises `ha_heartbeat_supported`, successful HA polls renew its ownership lease with `heartbeat=ha` while Home Assistant owns control. The heartbeat never takes ownership from the wall controller. Compatible firmware starts in wall control after reboot and returns to wall control after its ownership lease expires without a heartbeat or accepted control command. Read `ha_control_lease_seconds` for the running firmware's value: older firmware uses 120 seconds; the 2026-11-28 update uses 300 seconds. Older firmware without this feature receives no heartbeat requests. Offline fallback requires a separate ESP32 firmware deployment.

| Version | Changes |
| --- | --- |
| 1.1.9 | Expose physical preparation, cooling and HVAC-link feedback for reliable RoomMind thermal learning. |
| 1.1.8 | Ten-minute last-known-state grace and bounded latest-command retries; serialized requests, quieter transient errors, pending-state attributes, and wall-control cancellation. |
| 1.1.7 | Renew compatible firmware's HA ownership lease while HA owns control; preserve deliberate wall-panel selection. Requires a separate firmware update for offline fallback. |
| 1.1.6 | Prevent Zone climate commands while Wall controller is selected; correct the idle MagIQcool climate state. |
| 1.1.5 | Improve climate command errors and status refresh; keep fan speed controls available while off. |
| 1.1.4 | Improve HTTP polling and command timeout handling during intermittent ESP32 responses. |

Dashboard display:  
![dash](Images/dash.PNG)

Details showing fan speed selection and option to use temperature mode:  
![z1detail](Images/z1detail.PNG)  

![z1detailfan](Images/fan.png)

Dashboard with Logbook:
![dashboardwithlog](Images/Dashboard_Log.PNG)
