"""NVMe health of an SSD behind a USB-to-NVMe bridge, read with smartctl.

Behind a USB bridge the kernel exposes the SSD as a SCSI disk (``/dev/sda``): there is no
``/dev/nvme0``, no nvme hwmon sensor and no NVMe admin passthrough. Bridges from ASMedia,
JMicron and Realtek tunnel the NVMe SMART / Health log through vendor SCSI commands, which
smartmontools (>= 7.1) speaks (``-d sntasmedia`` / ``sntjmicron`` / ``sntrealtek``).

Two halves, like the native NVMe path (privileged dump, unprivileged read):

* ``dump_loop`` / ``probe_once`` (privileged sidecar ``usb-nvme-smart``): find a disk behind
  a known bridge from sysfs, run ``smartctl --json`` and leave the JSON in a shared file.
* ``SmartctlNvmeSource`` (unprivileged node-agent): parse that file into the same ``nvme_*``
  fields the native source publishes (see ``nvme_source``).

Both halves share ``parse_smartctl`` -- the only place that maps smartctl's JSON onto the
published fields and decides, from smartctl's exit status, whether the data is usable.

Stdlib only: the sidecar runs ``python -m app.smartctl_nvme`` without importing FastAPI.
"""
from __future__ import annotations

import argparse
import glob
import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass

from .nvme_source import smart_fields

log = logging.getLogger("piwatch.smartctl_nvme")

# USB vendor ID of the bridge chip -> smartctl device type (smartctl -d).
BRIDGE_TYPES = {
    "174c": "sntasmedia",
    "152d": "sntjmicron",
    "0bda": "sntrealtek",
}

# smartctl's exit status is a bit mask (smartctl(8), "RETURN VALUES"). Bit 0 = command line
# did not parse, bit 1 = the device could not be opened: no data at all. Bits 2..7 report
# problems *with* or *found in* the data (failed command, SMART failing, error log entries,
# ...) -- the JSON is still there and, for the NVMe health log, usually complete, so those
# are accepted as long as the health log itself is present.
SMARTCTL_NO_DATA_BITS = 0b11

SMARTCTL_TIMEOUT_S = 15

# smartctl's NVMe health log -> nvme-cli's key names (the ones nvme_source publishes).
_HEALTH_LOG_KEYS = {
    "percentage_used": "percent_used",
    "available_spare": "avail_spare",
    "available_spare_threshold": "spare_thresh",
    "host_reads": "host_read_commands",
    "host_writes": "host_write_commands",
}


# ------------------------------------------------------------------ parsing (shared)


def parse_smartctl(doc: object) -> dict:
    """``smartctl --json -i -A`` output of an NVMe device as published ``nvme_*`` fields.

    ``{}`` when the document is not usable: not a dict, smartctl could not parse its
    arguments or open the device (exit status bits 0/1), or no NVMe health log in it.
    """
    if not isinstance(doc, dict):
        return {}
    status = (doc.get("smartctl") or {}).get("exit_status", 0)
    if not isinstance(status, int) or status & SMARTCTL_NO_DATA_BITS:
        return {}
    health = doc.get("nvme_smart_health_information_log")
    if not isinstance(health, dict):
        return {}

    normalised = {_HEALTH_LOG_KEYS.get(key, key): value for key, value in health.items()}
    out = smart_fields(normalised)

    temp = (doc.get("temperature") or {}).get("current", health.get("temperature"))
    if isinstance(temp, (int, float)):
        out["nvme_temp_c"] = float(temp)
    if doc.get("model_name"):
        out["nvme_model"] = str(doc["model_name"]).strip()
    if doc.get("firmware_version"):
        out["nvme_firmware"] = str(doc["firmware_version"]).strip()
    if doc.get("serial_number"):
        out["nvme_serial"] = str(doc["serial_number"]).strip()
    capacity = (doc.get("user_capacity") or {}).get("bytes", doc.get("nvme_total_capacity"))
    if isinstance(capacity, int):
        out["nvme_capacity_bytes"] = capacity
    return out


# ------------------------------------------------------------------ agent side (unprivileged)


class SmartctlNvmeSource:
    """``NvmeHealthSource`` over the JSON the ``usb-nvme-smart`` sidecar leaves in ``path``."""

    def __init__(self, path: str | None) -> None:
        self.path = path

    def read(self) -> dict:
        if not self.path:
            return {}
        try:
            with open(self.path) as f:
                return parse_smartctl(json.load(f))
        except (OSError, ValueError):
            return {}


# ------------------------------------------------------------------ sidecar side (privileged)


@dataclass(frozen=True)
class Target:
    """A disk to ask: block device name, smartctl ``-d`` type and device node path."""

    block: str
    device_type: str
    device: str


def usb_vendor_id(sys_root: str, block: str) -> str | None:
    """USB vendor ID of the USB device a SCSI disk hangs off, or None if it is not on USB.

    ``/sys/block/<block>/device`` resolves into the USB device's subtree; the nearest
    ancestor that has an ``idVendor`` attribute is the bridge (``idVendor`` is only
    present on USB device nodes, not on interfaces, hosts or targets).
    """
    path = os.path.realpath(f"{sys_root}/block/{block}/device")
    root = os.path.realpath(sys_root)
    while path.startswith(root) and path != root:
        try:
            with open(f"{path}/idVendor") as f:
                return f.read().strip().lower()
        except OSError:
            path = os.path.dirname(path)
    return None


def find_target(
    sys_root: str,
    dev_root: str,
    type_override: str | None = None,
    device_override: str | None = None,
) -> tuple[Target | None, str | None]:
    """The disk to query and, when there is none, why (for a single log line).

    Detection: the first USB-attached SCSI disk (``sd*``) whose bridge vendor ID is in
    ``BRIDGE_TYPES``. ``type_override`` skips the vendor lookup (bridges we do not know);
    ``device_override`` names the device node explicitly (its basename is the block name).
    A reason of None together with no target means "no USB disk at all" (the normal case).
    """
    if device_override:
        block = os.path.basename(device_override)
        device_type = type_override or BRIDGE_TYPES.get(usb_vendor_id(sys_root, block) or "")
        if not device_type:
            return None, f"{device_override}: bridge unknown, set PIWATCH_SMARTCTL_DEVICE_TYPE"
        return Target(block, device_type, device_override), None

    unknown: list[str] = []
    for path in sorted(glob.glob(f"{sys_root}/block/sd*")):
        block = os.path.basename(path)
        vendor = usb_vendor_id(sys_root, block)
        if vendor is None:
            continue  # not USB-attached (internal SATA, ...)
        device_type = type_override or BRIDGE_TYPES.get(vendor)
        if device_type:
            return Target(block, device_type, f"{dev_root}/{block}"), None
        unknown.append(f"{block} (USB vendor {vendor})")
    if unknown:
        return None, (
            f"USB disk(s) {', '.join(unknown)} not behind a known NVMe bridge "
            f"({', '.join(sorted(BRIDGE_TYPES))}); set PIWATCH_SMARTCTL_DEVICE_TYPE if it is an NVMe SSD"
        )
    return None, None


def run_smartctl(target: Target) -> tuple[dict, str | None]:
    """Run ``smartctl --json -d <type> -i -A <device>``; (parsed document, error).

    A non-zero exit code is not an error here: it is a bit mask and the JSON may still be
    usable (see ``SMARTCTL_NO_DATA_BITS``); ``parse_smartctl`` decides.
    """
    cmd = ["smartctl", "--json", "-d", target.device_type, "-i", "-A", target.device]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=SMARTCTL_TIMEOUT_S, text=True, check=False)
    except FileNotFoundError:
        return {}, "smartctl is not installed"
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, f"smartctl failed to run: {exc}"
    try:
        doc = json.loads(result.stdout)
    except ValueError:
        return {}, f"smartctl exit {result.returncode}: no JSON output"
    return (doc if isinstance(doc, dict) else {}), None


class OnceLogger:
    """Logs a message when it changes, so a permanent condition costs one line, not one a minute."""

    def __init__(self) -> None:
        self._last: str | None = None

    def __call__(self, message: str | None) -> None:
        if message == self._last:
            return
        self._last = message
        if message:
            log.warning(message)


def probe_once(
    out_path: str,
    sys_root: str,
    dev_root: str,
    type_override: str | None,
    device_override: str | None,
    report: OnceLogger,
) -> bool:
    """One probe: write ``out_path`` (atomically) when data was read, else remove it so
    stale values cannot outlive a pulled drive. True if data was written."""
    doc: dict = {}
    target, reason = find_target(sys_root, dev_root, type_override, device_override)
    if target:
        doc, reason = run_smartctl(target)
        if reason is None and not parse_smartctl(doc):
            status = (doc.get("smartctl") or {}).get("exit_status")
            reason = f"smartctl -d {target.device_type} {target.device} returned no NVMe health log (exit status {status})"
    report(reason)
    if target and reason is None:
        tmp = f"{out_path}.tmp"
        with open(tmp, "w") as f:
            json.dump(doc, f)
        os.replace(tmp, out_path)
        return True
    for stale in (out_path, f"{out_path}.tmp"):
        try:
            os.remove(stale)
        except FileNotFoundError:
            pass
    return False


def dump_loop(out_path: str, interval_s: float) -> None:
    sys_root = os.environ.get("PIWATCH_SYS", "/sys")
    dev_root = os.environ.get("PIWATCH_DEV", "/dev")
    type_override = os.environ.get("PIWATCH_SMARTCTL_DEVICE_TYPE") or None
    device_override = os.environ.get("PIWATCH_SMARTCTL_DEVICE") or None
    report = OnceLogger()
    while True:
        try:
            probe_once(out_path, sys_root, dev_root, type_override, device_override, report)
        except Exception:  # the loop must outlive any single bad probe
            log.exception("probe failed")
        time.sleep(interval_s)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Dump smartctl NVMe health of a USB-bridged SSD")
    parser.add_argument("--out", required=True, help="file the JSON is written to")
    parser.add_argument("--interval", type=float, default=60.0, help="seconds between probes")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    dump_loop(args.out, args.interval)


if __name__ == "__main__":
    main()
