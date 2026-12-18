"""Runtime data and time values, with no access to evidence or launchd."""

from dataclasses import dataclass, field
from datetime import datetime, timezone

# Bound every launchctl call; a stale job can hang after its program disappears.
LAUNCHCTL_TIMEOUT_SEC = 15.0


COMPONENT_STATES = frozenset({
    "running", "idle", "gave_up", "missing_permission", "storage_error", "disabled",
})
CURRENT_RECORD_FORMAT_VERSION = 2


@dataclass(frozen=True)
class Progress:
    seq: int
    last_done_at: str


@dataclass(frozen=True)
class Component:
    state: str
    detail: str = ""

    def __post_init__(self) -> None:
        if self.state not in COMPONENT_STATES:
            raise ValueError(f"invalid runtime component state: {self.state}")


@dataclass(frozen=True)
class RuntimeRecord:
    generation: str
    pid: int
    process_start_time: str
    version: str
    code_fingerprint: str
    started_at: str
    written_at: str
    progress: dict[str, Progress] = field(default_factory=dict)
    components: dict[str, Component] = field(default_factory=dict)
    config_fingerprint: str = "unknown"
    database_schema_version: int = 0
    record_format_version: int = CURRENT_RECORD_FORMAT_VERSION
    # Optional, written by the daemon about itself; records without them read as 0 / "".
    resident_mb: int = 0
    memory_restarted_at: str = ""
    memory_restarted_mb: int = 0
    mcp_processes: int = 0
    mcp_resident_mb: int = 0


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()
