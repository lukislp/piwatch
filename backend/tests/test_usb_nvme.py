"""NVMe health of an SSD behind a USB bridge (app.smartctl_nvme) and the source abstraction
(app.nvme_source) that makes it indistinguishable from a native NVMe drive."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# See the note in test_units.py: app.node_agent calls os.uname() at import time.
if not hasattr(os, "uname"):
    _stub_uname = types.SimpleNamespace(nodename="stub-host")
    os.uname = lambda: _stub_uname  # type: ignore[attr-defined]

from app import node_agent, nvme_source, smartctl_nvme

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


# What the Force MP600 behind the ASMedia bridge must publish (values from the verified
# `smartctl -d sntasmedia -i -A /dev/sda` run: 38 C, spare 100% / threshold 5%, 7% used).
EXPECTED_ASMEDIA = {
    "nvme_percent_used": 7,
    "nvme_avail_spare": 100,
    "nvme_spare_thresh": 5,
    "nvme_power_on_hours": 4382,
    "nvme_unsafe_shutdowns": 41,
    "nvme_media_errors": 0,
    "nvme_critical_warning": 0,
    "nvme_power_cycles": 183,
    "nvme_data_units_read": 18348807,
    "nvme_data_units_written": 24136520,
    "nvme_host_read_commands": 182650119,
    "nvme_host_write_commands": 311207423,
    "nvme_controller_busy_time": 7421,
    "nvme_warning_temp_time": 0,
    "nvme_critical_comp_time": 0,
    "nvme_num_err_log_entries": 0,
    "nvme_temp_c": 38.0,
    "nvme_model": "Force MP600",
    "nvme_firmware": "EGFM13.2",
    "nvme_serial": "21198239000127800123",
    "nvme_capacity_bytes": 500107862016,
}


# ------------------------------------------------------------------ parse_smartctl


def test_parse_maps_smartctl_json_onto_the_native_fields():
    assert smartctl_nvme.parse_smartctl(fixture("smartctl_nvme_asmedia.json")) == EXPECTED_ASMEDIA


def test_parse_publishes_exactly_the_native_smart_keys():
    """Same key set as the native source: dashboards and alerts see no difference."""
    out = smartctl_nvme.parse_smartctl(fixture("smartctl_nvme_asmedia.json"))
    smart_keys = {k for k in out if k.removeprefix("nvme_") in nvme_source.NVME_SMART_FIELDS}
    assert smart_keys == {f"nvme_{f}" for f in nvme_source.NVME_SMART_FIELDS}


def test_parse_accepts_nonzero_exit_status_when_the_health_log_is_there():
    """Exit status 64 = "error log contains entries" (a bit mask, not a failure): data is valid."""
    doc = fixture("smartctl_nvme_asmedia_exit64.json")
    assert doc["smartctl"]["exit_status"] == 64
    out = smartctl_nvme.parse_smartctl(doc)
    assert out["nvme_num_err_log_entries"] == 3
    assert out["nvme_temp_c"] == 41.0
    assert out["nvme_model"] == "Force MP600"


@pytest.mark.parametrize("status", [4, 8, 16, 32, 64, 128, 64 | 8])
def test_parse_accepts_every_status_bit_above_the_open_failure_bits(status):
    doc = fixture("smartctl_nvme_asmedia.json")
    doc["smartctl"]["exit_status"] = status
    assert smartctl_nvme.parse_smartctl(doc)["nvme_percent_used"] == 7


@pytest.mark.parametrize("status", [1, 2, 3, 2 | 64])
def test_parse_rejects_command_line_and_open_failures(status):
    doc = fixture("smartctl_nvme_asmedia.json")
    doc["smartctl"]["exit_status"] = status
    assert smartctl_nvme.parse_smartctl(doc) == {}


def test_parse_unsupported_bridge_yields_nothing():
    assert smartctl_nvme.parse_smartctl(fixture("smartctl_nvme_unsupported_bridge.json")) == {}


def test_parse_without_health_log_yields_nothing():
    doc = fixture("smartctl_nvme_asmedia.json")
    del doc["nvme_smart_health_information_log"]
    assert smartctl_nvme.parse_smartctl(doc) == {}


@pytest.mark.parametrize("doc", [None, [], "x", 3, {"smartctl": {"exit_status": "0"}}])
def test_parse_tolerates_garbage(doc):
    assert smartctl_nvme.parse_smartctl(doc) == {}


def test_parse_falls_back_to_log_temperature_and_namespace_capacity():
    doc = fixture("smartctl_nvme_asmedia.json")
    del doc["temperature"]
    del doc["user_capacity"]
    out = smartctl_nvme.parse_smartctl(doc)
    assert out["nvme_temp_c"] == 38.0
    assert out["nvme_capacity_bytes"] == 500107862016


# ------------------------------------------------------------------ agent-side source


def test_source_reads_the_sidecar_dump(tmp_path):
    dump = tmp_path / "smartctl-nvme.json"
    dump.write_text(json.dumps(fixture("smartctl_nvme_asmedia.json")))
    assert smartctl_nvme.SmartctlNvmeSource(str(dump)).read() == EXPECTED_ASMEDIA


def test_source_is_empty_without_file_config_or_valid_json(tmp_path):
    assert smartctl_nvme.SmartctlNvmeSource(None).read() == {}
    assert smartctl_nvme.SmartctlNvmeSource(str(tmp_path / "absent.json")).read() == {}
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    assert smartctl_nvme.SmartctlNvmeSource(str(bad)).read() == {}


# ------------------------------------------------------------------ bridge detection


def make_usb_disk(sys_root: Path, monkeypatch, block: str, vendor: str | None, usb_port: str = "1-2"):
    """Fake sysfs for one SCSI disk. With a vendor it hangs below a USB device node (the one
    with idVendor); without, below a plain SATA host. /sys/block/<block>/device is a symlink
    into that tree, like on a real kernel."""
    if vendor is not None:
        usb_dev = sys_root / "devices/platform/axi/xhci/usb1" / usb_port
        usb_dev.mkdir(parents=True, exist_ok=True)
        (usb_dev / "idVendor").write_text(vendor + "\n")
        # (real names contain colons, e.g. 1-2:1.0 and 0:0:0:0; avoided so Windows can run this)
        scsi = usb_dev / f"{usb_port}-if1.0/host0/target0/lun0"
    else:
        scsi = sys_root / f"devices/pci0000/ata1/host0/target0/{block}-lun0"
    scsi.mkdir(parents=True, exist_ok=True)
    blk = sys_root / "block" / block
    blk.mkdir(parents=True, exist_ok=True)
    link = blk / "device"
    try:
        os.symlink(os.path.relpath(scsi, blk), link)
    except OSError:  # Windows without the symlink privilege: emulate the resolution instead
        real = os.path.realpath
        monkeypatch.setattr(
            smartctl_nvme.os.path,
            "realpath",
            lambda p, *a, **k: str(scsi) if os.path.normpath(p) == os.path.normpath(link) else real(p, *a, **k),
        )


@pytest.mark.parametrize(
    ("vendor", "device_type"),
    [("174c", "sntasmedia"), ("152d", "sntjmicron"), ("0bda", "sntrealtek"), ("174C", "sntasmedia")],
)
def test_find_target_maps_usb_vendor_to_smartctl_type(tmp_path, monkeypatch, vendor, device_type):
    make_usb_disk(tmp_path, monkeypatch, "sda", vendor)
    target, reason = smartctl_nvme.find_target(str(tmp_path), "/host/dev")
    assert reason is None
    assert target == smartctl_nvme.Target("sda", device_type, "/host/dev/sda")


def test_find_target_unknown_bridge_names_the_vendor_and_the_override(tmp_path, monkeypatch):
    make_usb_disk(tmp_path, monkeypatch, "sda", "1234")
    target, reason = smartctl_nvme.find_target(str(tmp_path), "/dev")
    assert target is None
    assert "sda" in reason and "1234" in reason and "PIWATCH_SMARTCTL_DEVICE_TYPE" in reason


def test_find_target_ignores_non_usb_disks_silently(tmp_path, monkeypatch):
    make_usb_disk(tmp_path, monkeypatch, "sda", None)
    assert smartctl_nvme.find_target(str(tmp_path), "/dev") == (None, None)


def test_find_target_without_any_disk_is_silent(tmp_path):
    assert smartctl_nvme.find_target(str(tmp_path / "no-sys"), "/dev") == (None, None)


def test_find_target_skips_unknown_bridge_for_a_later_known_one(tmp_path, monkeypatch):
    make_usb_disk(tmp_path, monkeypatch, "sda", "1234", usb_port="1-1")
    make_usb_disk(tmp_path, monkeypatch, "sdb", "152d", usb_port="1-3")
    target, reason = smartctl_nvme.find_target(str(tmp_path), "/dev")
    assert reason is None
    assert target == smartctl_nvme.Target("sdb", "sntjmicron", "/dev/sdb")


def test_type_override_wins_over_detection_and_unlocks_unknown_bridges(tmp_path, monkeypatch):
    make_usb_disk(tmp_path, monkeypatch, "sda", "1234")
    target, reason = smartctl_nvme.find_target(str(tmp_path), "/dev", type_override="sntasmedia")
    assert reason is None
    assert target == smartctl_nvme.Target("sda", "sntasmedia", "/dev/sda")


def test_device_override_names_the_node_explicitly(tmp_path, monkeypatch):
    make_usb_disk(tmp_path, monkeypatch, "sdc", "0bda")
    target, reason = smartctl_nvme.find_target(str(tmp_path), "/dev", device_override="/host/dev/sdc")
    assert reason is None
    assert target == smartctl_nvme.Target("sdc", "sntrealtek", "/host/dev/sdc")
    target, reason = smartctl_nvme.find_target(
        str(tmp_path), "/dev", type_override="sntasmedia", device_override="/host/dev/sdz"
    )
    assert target == smartctl_nvme.Target("sdz", "sntasmedia", "/host/dev/sdz")


def test_device_override_with_unknown_bridge_and_no_type_is_a_reason(tmp_path, monkeypatch):
    make_usb_disk(tmp_path, monkeypatch, "sda", "1234")
    target, reason = smartctl_nvme.find_target(str(tmp_path), "/dev", device_override="/dev/sda")
    assert target is None
    assert "PIWATCH_SMARTCTL_DEVICE_TYPE" in reason


# ------------------------------------------------------------------ smartctl invocation / probe


def fake_smartctl(monkeypatch, stdout: str, returncode: int = 0, calls: list | None = None):
    def fake_run(cmd, **kwargs):
        if calls is not None:
            calls.append(cmd)
        return types.SimpleNamespace(stdout=stdout, returncode=returncode)

    monkeypatch.setattr(smartctl_nvme.subprocess, "run", fake_run)


def test_run_smartctl_asks_for_json_identity_and_attributes(monkeypatch):
    calls: list = []
    fake_smartctl(monkeypatch, json.dumps(fixture("smartctl_nvme_asmedia.json")), calls=calls)
    target = smartctl_nvme.Target("sda", "sntasmedia", "/host/dev/sda")
    doc, reason = smartctl_nvme.run_smartctl(target)
    assert reason is None and doc["model_name"] == "Force MP600"
    assert calls == [["smartctl", "--json", "-d", "sntasmedia", "-i", "-A", "/host/dev/sda"]]


def test_run_smartctl_keeps_the_json_of_a_nonzero_exit(monkeypatch):
    fake_smartctl(monkeypatch, json.dumps(fixture("smartctl_nvme_asmedia_exit64.json")), returncode=64)
    doc, reason = smartctl_nvme.run_smartctl(smartctl_nvme.Target("sda", "sntasmedia", "/dev/sda"))
    assert reason is None
    assert smartctl_nvme.parse_smartctl(doc)["nvme_num_err_log_entries"] == 3


def test_run_smartctl_reports_missing_binary_timeout_and_garbage(monkeypatch):
    target = smartctl_nvme.Target("sda", "sntasmedia", "/dev/sda")

    def missing(cmd, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(smartctl_nvme.subprocess, "run", missing)
    assert smartctl_nvme.run_smartctl(target) == ({}, "smartctl is not installed")

    def hang(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 15)

    monkeypatch.setattr(smartctl_nvme.subprocess, "run", hang)
    assert "failed to run" in smartctl_nvme.run_smartctl(target)[1]

    fake_smartctl(monkeypatch, "Smartctl open device: failed", returncode=2)
    assert "no JSON output" in smartctl_nvme.run_smartctl(target)[1]


def probe(tmp_path, monkeypatch, report=None, **kwargs):
    out = tmp_path / "out" / "smartctl-nvme.json"
    out.parent.mkdir(exist_ok=True)
    wrote = smartctl_nvme.probe_once(
        str(out), str(tmp_path / "sys"), "/host/dev", kwargs.get("type"), kwargs.get("device"),
        report or smartctl_nvme.OnceLogger(),
    )
    return wrote, out


def test_probe_writes_a_dump_the_agent_source_reads_back(tmp_path, monkeypatch):
    make_usb_disk(tmp_path / "sys", monkeypatch, "sda", "174c")
    fake_smartctl(monkeypatch, json.dumps(fixture("smartctl_nvme_asmedia.json")))
    wrote, out = probe(tmp_path, monkeypatch)
    assert wrote
    assert not Path(f"{out}.tmp").exists()
    assert smartctl_nvme.SmartctlNvmeSource(str(out)).read() == EXPECTED_ASMEDIA


def test_probe_nonzero_but_valid_exit_still_writes(tmp_path, monkeypatch):
    make_usb_disk(tmp_path / "sys", monkeypatch, "sda", "174c")
    fake_smartctl(monkeypatch, json.dumps(fixture("smartctl_nvme_asmedia_exit64.json")), returncode=64)
    wrote, out = probe(tmp_path, monkeypatch)
    assert wrote and out.exists()


def test_probe_unsupported_bridge_writes_nothing_and_removes_stale_dump(tmp_path, monkeypatch):
    make_usb_disk(tmp_path / "sys", monkeypatch, "sda", "174c")
    out = tmp_path / "out" / "smartctl-nvme.json"
    out.parent.mkdir()
    out.write_text("{}")  # left over from an earlier, working drive
    fake_smartctl(monkeypatch, json.dumps(fixture("smartctl_nvme_unsupported_bridge.json")), returncode=2)
    wrote, _ = probe(tmp_path, monkeypatch)
    assert not wrote and not out.exists()


def test_probe_logs_a_permanent_problem_once_and_never_raises(tmp_path, monkeypatch, caplog):
    make_usb_disk(tmp_path / "sys", monkeypatch, "sda", "1234")  # unknown bridge
    report = smartctl_nvme.OnceLogger()
    with caplog.at_level(logging.INFO, logger="piwatch.smartctl_nvme"):
        for _ in range(5):
            wrote, _ = probe(tmp_path, monkeypatch, report=report)
            assert not wrote
    lines = [r for r in caplog.records if r.name == "piwatch.smartctl_nvme"]
    assert len(lines) == 1
    assert "not behind a known NVMe bridge" in lines[0].getMessage()


def test_probe_with_no_usb_disk_is_silent(tmp_path, monkeypatch, caplog):
    with caplog.at_level(logging.INFO, logger="piwatch.smartctl_nvme"):
        wrote, _ = probe(tmp_path, monkeypatch)
    assert not wrote and not caplog.records


def test_probe_never_calls_smartctl_without_a_known_bridge(tmp_path, monkeypatch):
    make_usb_disk(tmp_path / "sys", monkeypatch, "sda", "1234")
    calls: list = []
    fake_smartctl(monkeypatch, "{}", calls=calls)
    probe(tmp_path, monkeypatch)
    assert calls == []


# ------------------------------------------------------------------ one abstraction, two sources


class Fixed:
    def __init__(self, data: dict) -> None:
        self.data = data

    def read(self) -> dict:
        return self.data


def test_first_available_prefers_the_first_source_with_data():
    assert nvme_source.first_available([Fixed({}), Fixed({"a": 1}), Fixed({"b": 2})]) == {"a": 1}
    assert nvme_source.first_available([Fixed({"a": 1}), Fixed({"b": 2})]) == {"a": 1}
    assert nvme_source.first_available([Fixed({}), Fixed({})]) == {}


def test_agent_uses_the_usb_source_when_there_is_no_native_nvme(tmp_path, monkeypatch):
    dump = tmp_path / "smartctl-nvme.json"
    dump.write_text(json.dumps(fixture("smartctl_nvme_asmedia.json")))
    monkeypatch.setattr(node_agent, "SYS", str(tmp_path / "no-sys"))  # no hwmon, no nvme block
    monkeypatch.setattr(node_agent, "NVME_SMART_FILE", str(tmp_path / "absent-smart.json"))
    monkeypatch.setattr(node_agent, "NVME_IDCTRL_FILE", str(tmp_path / "absent-id.json"))
    monkeypatch.setattr(node_agent, "SMARTCTL_NVME_FILE", str(dump))
    monkeypatch.setattr(node_agent, "PROC", str(tmp_path / "no-proc"))
    monkeypatch.setattr(node_agent, "_last_nvme_io", None)
    payload = node_agent.metrics()
    for key, value in EXPECTED_ASMEDIA.items():
        assert payload[key] == value


def test_native_nvme_wins_and_is_unchanged_by_the_usb_fallback(tmp_path, monkeypatch):
    """With a native drive present the USB dump is ignored and the native fields are exactly
    what read_nvme_* produced before the fallback existed."""
    sys_dir = tmp_path / "sys"
    hwmon = sys_dir / "class/hwmon/hwmon1"
    hwmon.mkdir(parents=True)
    (hwmon / "name").write_text("nvme\n")
    (hwmon / "temp1_input").write_text("36800\n")
    block = sys_dir / "block/nvme0n1"
    (block / "device").mkdir(parents=True)
    (block / "device/model").write_text("Samsung SSD 980\n")
    (block / "size").write_text("1953525168\n")
    smart = tmp_path / "smart.json"
    smart.write_text(json.dumps({"percent_used": 3, "avail_spare": 100, "spare_thresh": 10, "temperature": 310}))
    idctrl = tmp_path / "id.json"
    idctrl.write_text(json.dumps({"fr": "5B2QGXA7", "sn": "S6RLNJ0T"}))
    usb = tmp_path / "usb.json"
    usb.write_text(json.dumps(fixture("smartctl_nvme_asmedia.json")))
    monkeypatch.setattr(node_agent, "SYS", str(sys_dir))
    monkeypatch.setattr(node_agent, "NVME_SMART_FILE", str(smart))
    monkeypatch.setattr(node_agent, "NVME_IDCTRL_FILE", str(idctrl))
    monkeypatch.setattr(node_agent, "SMARTCTL_NVME_FILE", str(usb))
    assert node_agent.read_nvme_health() == {
        "nvme_temp_c": 36.8,
        "nvme_model": "Samsung SSD 980",
        "nvme_capacity_bytes": 1953525168 * 512,
        "nvme_percent_used": 3,
        "nvme_avail_spare": 100,
        "nvme_spare_thresh": 10,
        "nvme_firmware": "5B2QGXA7",
        "nvme_serial": "S6RLNJ0T",
    }


def test_no_nvme_at_all_publishes_a_null_temperature_and_no_smart_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(node_agent, "SYS", str(tmp_path / "no-sys"))
    monkeypatch.setattr(node_agent, "NVME_SMART_FILE", str(tmp_path / "a.json"))
    monkeypatch.setattr(node_agent, "NVME_IDCTRL_FILE", str(tmp_path / "b.json"))
    monkeypatch.setattr(node_agent, "SMARTCTL_NVME_FILE", str(tmp_path / "c.json"))
    monkeypatch.setattr(node_agent, "PROC", str(tmp_path / "no-proc"))
    payload = node_agent.metrics()
    assert payload["nvme_temp_c"] is None
    assert not [k for k in payload if k.startswith("nvme_") and k != "nvme_temp_c"]
