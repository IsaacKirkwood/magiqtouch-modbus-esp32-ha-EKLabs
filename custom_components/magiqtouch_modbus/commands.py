"""Bounded latest-value intents; no network or HA dependencies."""
from dataclasses import dataclass

GRACE_SECONDS = 600


@dataclass
class Command:
    payload: str
    expires: float


def matches(payload, data):
    """Compare with board-reported requests, never infer physical cooling."""
    key, value = payload.split("=", 1)
    magiqcool = data.get("controller_protocol") == "magiqcool"
    if key == "override":
        return data.get("magiqcool_override") is (value == "on")
    if key == "power":
        actual = data.get("magiqcool_requested_power") if magiqcool else data.get("system_power")
        return actual is not None and bool(actual) == (value == "on")
    if key == "mode":
        return data.get("system_mode") == int(value)
    if key == "fanspeed":
        field = "magiqcool_requested_fan_speed" if magiqcool else (
            "heater_fanspeed" if data.get("system_mode") == 4 else "evap_fanspeed")
        return data.get(field) == int(value)
    field = {"temp": "target_temp", "temp2": "target_temp_zone2",
             "zone1": "heater_zone1_enabled", "zone2": "heater_zone2_enabled"}.get(key)
    if field:
        expected = int(value) if key.startswith("temp") else int(value == "on")
        return data.get(field) == expected
    return False


class CommandQueue:
    def __init__(self):
        self.pending = {}
        self.generation = 0

    def put(self, payloads, now):
        for payload in payloads:
            key = payload.split("=", 1)[0]
            current = self.pending.get(key)
            if current is None or current.payload != payload:
                self.pending[key] = Command(payload, now + GRACE_SECONDS)
                self.generation += 1

    def expire(self, now):
        expired = [key for key, item in self.pending.items() if now >= item.expires]
        for key in expired:
            del self.pending[key]
        return expired

    def confirm(self, data):
        for key, item in list(self.pending.items()):
            if matches(item.payload, data):
                del self.pending[key]

    def ordered(self):
        priority = {"override": 0, "mode": 1, "temp": 2, "temp2": 2,
                    "zone1": 3, "zone2": 3, "fanspeed": 4, "power": 5}
        return sorted(self.pending.items(), key=lambda pair: (
            -1 if pair[1].payload == "power=off" else priority.get(pair[0], 4)))
