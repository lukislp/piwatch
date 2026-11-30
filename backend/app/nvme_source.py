"""One abstraction for "NVMe health of this node's disk".

The node-agent publishes the same ``nvme_*`` fields (see ``NVME_SMART_FIELDS`` plus model,
firmware, serial, capacity and temperature) no matter how the drive is attached, so the
dashboard and the alert rules never care. A source is anything that can produce that field
dict; the agent asks its sources in order and uses the first one that has data:

* native NVMe (``/dev/nvme0``): the kernel nvme hwmon sensor, sysfs and the nvme-cli dumps
  (implemented in ``node_agent``);
* an NVMe SSD behind a USB bridge (``/dev/sdX``): smartctl's NVMe log, see ``smartctl_nvme``.

Stdlib only: the privileged sidecar imports this without pulling in FastAPI.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Protocol

# Keys of the SMART / Health log (NVMe log page 0x02) that are published as ``nvme_<key>``.
# The names are nvme-cli's JSON names; every source normalises to them.
NVME_SMART_FIELDS = (
    "percent_used",
    "avail_spare",
    "spare_thresh",
    "power_on_hours",
    "unsafe_shutdowns",
    "media_errors",
    "critical_warning",
    "power_cycles",
    "data_units_read",
    "data_units_written",
    "host_read_commands",
    "host_write_commands",
    "controller_busy_time",
    "warning_temp_time",
    "critical_comp_time",
    "num_err_log_entries",
)

# NVMe "data units" are 512000-byte units per the NVMe spec (not 512-byte sectors).
NVME_DATA_UNIT_BYTES = 512_000


class NvmeHealthSource(Protocol):
    """Reads the NVMe health of the node's disk as published ``nvme_*`` fields.

    ``read()`` returns ``{}`` when the source has nothing (no such drive, no permission,
    unusable output) and never raises.
    """

    def read(self) -> dict: ...


def smart_fields(log: Mapping[str, Any]) -> dict:
    """The published ``nvme_*`` SMART fields of an nvme-cli-style health log dict.

    The single place that knows which keys are published; every source normalises its
    own log into nvme-cli's key names first.
    """
    return {f"nvme_{key}": log[key] for key in NVME_SMART_FIELDS if key in log}


def first_available(sources: Iterable[NvmeHealthSource]) -> dict:
    """Fields of the first source that has any data, else ``{}``."""
    for source in sources:
        data = source.read()
        if data:
            return data
    return {}
