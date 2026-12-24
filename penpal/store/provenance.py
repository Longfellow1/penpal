"""Prototype only: source-declared role and capture observation, not authorship."""
from __future__ import annotations

from dataclasses import dataclass
import json

CHANNELS = ("keyboard_event_stream", "pasteboard_snapshot", "accessibility_snapshot", "source_record")
ROLES = ("user", "human", "assistant", "tool", "system")
VERSION = 1


def declared_role(raw: object) -> str | None:
    """Accept only explicit role claims in the structured adapter field, never arbitrary metadata."""
    if isinstance(raw, str) and raw.strip().lower() in ROLES:
        return raw.strip().lower()
    return None

def combined_declared_role(*values: object) -> str | None:
    """If multiple explicit source fields disagree, keep the role unknown."""
    present = [value for value in values if value is not None]
    normalized = [declared_role(value) for value in present]
    return normalized[0] if normalized and normalized[0] is not None and all(
        item == normalized[0] for item in normalized) else None


@dataclass(frozen=True)
class ProvenanceObservation:
    channel: str
    source_declared_role: str | None = None

    def __post_init__(self):
        if type(self.channel) is not str or self.channel not in CHANNELS:
            raise ValueError("unsupported observation channel")
        if self.source_declared_role is not None and (
            type(self.source_declared_role) is not str
            or self.channel != "source_record" or self.source_declared_role not in ROLES
        ):
            raise ValueError("unsupported role observation")

    def storage(self) -> str:
        return json.dumps({"version": VERSION, "channel": self.channel,
                           "source_declared_role": self.source_declared_role}, separators=(",", ":"))


def encode(value: object) -> str | None:
    # Host/import metadata does not enter this field.
    return value.storage() if type(value) is ProvenanceObservation else None


def _strict_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate provenance key")
        result[key] = value
    return result


def _reject_constant(_value: str):
    raise ValueError("non-JSON constant")


def view(raw: object) -> dict:
    """Only accept writer-canonical records in the trusted store (not signed attestations)."""
    result = {"observation_channel": "unknown", "source_declared_role": "unknown",
              "author_identity": "unknown", "input_action": "unknown", "provenance_state": "unknown"}
    if type(raw) is not str or len(raw) > 256 or not raw.isascii():
        return result
    try:
        data = json.loads(raw, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
        if (not isinstance(data, dict) or set(data) != {"version", "channel", "source_declared_role"}
                or type(data["version"]) is not int or data["version"] != VERSION):
            return result
        observed = ProvenanceObservation(data["channel"], data["source_declared_role"])
        # Only the dedicated writer's canonical fixed-enum representation is accepted.
        # Reordered, escaped, alternative numeric or whitespace encodings are unknown.
        if observed.storage() != raw:
            return result
    except (TypeError, ValueError):
        return result
    result.update(observation_channel=observed.channel, source_declared_role=observed.source_declared_role or "unknown",
                  provenance_state="recorded_observation")
    return result
