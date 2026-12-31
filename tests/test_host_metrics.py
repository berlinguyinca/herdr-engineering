"""Host metrics core sampler tests."""
import os
import platform
import time
from pathlib import Path

import pytest

from herdr_engineering import host_metrics
from herdr_engineering.host_metrics import HostSampler, parse_meminfo, parse_proc_stat

FX = Path(__file__).parent / "fixtures" / "host_metrics"


def _fx(name):
    return (FX / name).read_text()


def test_parse_helpers():
    assert parse_proc_stat(_fx("proc_stat_1.txt")) == (200, 1000)
    assert parse_meminfo(_fx("meminfo.txt"))["MemTotal"] == 16 * 1024**3


def test_cpu_percent_from_two_proc_stat_readings(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    s = HostSampler()
    files = {"/proc/stat": _fx("proc_stat_1.txt")}
    monkeypatch.setattr(s, "_read", lambda p: files[p])
    first = s.sample()
    assert "cpu" not in first and "net_rx_bps" not in first
    files["/proc/stat"] = _fx("proc_stat_2.txt")
    assert s.sample()["cpu"] == 50.0


def test_meminfo_percent_uses_memavailable(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    s = HostSampler()
    monkeypatch.setattr(s, "_read", lambda p: _fx("meminfo.txt") if p == "/proc/meminfo" else (_ for _ in ()).throw(OSError()))
    out = s.sample()
    assert out["mem"] == 75.0
    assert out["mem_total_b"] == 16 * 1024**3
    assert out["swap"] == 50.0


def test_missing_proc_files_omit_fields(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    s = HostSampler()

    def boom(_p):
        raise OSError("nope")
    monkeypatch.setattr(s, "_read", boom)
    out = s.sample()
    for k in ("cpu", "mem", "swap", "uptime_s", "net_rx_bps", "net_tx_bps", "mounts"):
        assert k not in out


def test_macos_branch_uses_vm_stat_and_sysctl(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    s = HostSampler()
    boot = int(host_metrics.time.time()) - 3600

    def run(argv):
        if argv[0] == "vm_stat":
            return _fx("vm_stat.txt")
        if argv[:2] == ["sysctl", "-n"]:
            if argv[2] == "hw.memsize":
                return str(16 * 1024**3)
            if argv[2] == "vm.swapusage":
                return _fx("swapusage.txt")
            if argv[2] == "kern.boottime":
                return f"{{ sec = {boot}, usec = 0 }} Mon"
        raise OSError("unavailable")
    monkeypatch.setattr(s, "_run", run)
    out = s.sample()
    assert 0 < out["mem"] < 100
    assert out["swap"] == 50.0
    assert 3599 <= out["uptime_s"] <= 3700
    assert "cpu" not in out


def test_real_sample_never_raises():
    out = HostSampler().sample()
    assert isinstance(out, dict)
    if platform.system() == "Linux":
        assert "mem" in out and "uptime_s" in out
        assert len(out.get("mounts", [])) <= 8


def _linux(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    s = HostSampler()
    return s


def test_disk_independent_of_proc_mounts_and_falls_back_to_ancestor(monkeypatch, tmp_path):
    s = _linux(monkeypatch)
    monkeypatch.setattr(host_metrics, "_herdr_data_dir", lambda: str(tmp_path / "missing" / "deeper"))
    seen = []
    real = os.statvfs

    def statvfs(p):
        seen.append(p)
        return real(p)
    monkeypatch.setattr(s, "_statvfs", statvfs)

    def read(p):
        raise OSError("no")
    monkeypatch.setattr(s, "_read", read)
    out = s.sample()
    assert "disk" in out and "mounts" not in out
    assert seen[0] == str(tmp_path)


def test_mounts_dedupe_by_device_sorted_and_capped(monkeypatch):
    s = _linux(monkeypatch)
    lines = []
    for i in range(10):
        lines.append(f"/dev/d{i} /m/{i:02d} ext4 rw 0 0")
        lines.append(f"/dev/d{i} /m/{i:02d}/bind ext4 rw 0 0")
    lines.append("/dev/d0 /a-first-bind ext4 rw 0 0")
    monkeypatch.setattr(s, "_read", lambda p: "\n".join(lines) if p == "/proc/mounts" else (_ for _ in ()).throw(OSError()))

    class V:
        f_blocks, f_frsize, f_bfree = 1000, 1, 500
    monkeypatch.setattr(s, "_statvfs", lambda p: V)
    devs = {}

    def st_dev(p):
        key = p.replace("/bind", "").replace("/a-first-bind", "/m/00")
        return devs.setdefault(key, len(devs))
    monkeypatch.setattr(s, "_st_dev", st_dev)
    mounts = s.sample()["mounts"]
    paths = [m["path"] for m in mounts]
    assert len(mounts) == 8
    assert paths == sorted(paths)
    assert "/m/00/bind" not in paths and "/m/01/bind" not in paths
    assert all("_dev" not in m for m in mounts)


def test_macos_cpu_uses_last_top_sample(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    s = HostSampler()
    top = ("CPU usage: 10.0% user, 5.0% sys, 85.0% idle\n"
           "CPU usage: 20.0% user, 10.0% sys, 70.0% idle\n")

    def run(argv):
        if argv[0] == "top":
            assert argv == ["top", "-l", "2", "-n", "0", "-s", "1"]
            return top
        raise OSError()
    monkeypatch.setattr(s, "_run", run)
    assert s.sample()["cpu"] == 30.0


def test_meminfo_without_memavailable_falls_back(monkeypatch):
    s = _linux(monkeypatch)
    txt = ("MemTotal: 1000 kB\nMemFree: 100 kB\nBuffers: 100 kB\nCached: 300 kB\n"
           "SwapTotal: 100 kB\nSwapFree: 50 kB\n")
    monkeypatch.setattr(s, "_read", lambda p: txt if p == "/proc/meminfo" else (_ for _ in ()).throw(OSError()))
    out = s.sample()
    assert out["mem"] == 50.0 and out["swap"] == 50.0


def test_net_rate_and_counter_reset(monkeypatch):
    s = _linux(monkeypatch)
    clock = [100.0]
    monkeypatch.setattr(host_metrics.time, "monotonic", lambda: clock[0])
    state = {"rx": 1000, "tx": 500}

    def read(p):
        if p == "/proc/net/dev":
            return ("h1\nh2\n  lo: 999 0 0 0 0 0 0 0 999 0\n"
                    f"eth0: {state['rx']} 0 0 0 0 0 0 0 {state['tx']} 0\n")
        raise OSError()
    monkeypatch.setattr(s, "_read", read)
    assert "net_rx_bps" not in s.sample()
    clock[0], state["rx"], state["tx"] = 102.0, 5000, 1500
    out = s.sample()
    assert out["net_rx_bps"] == 2000 and out["net_tx_bps"] == 500
    clock[0], state["rx"], state["tx"] = 104.0, 10, 10
    out = s.sample()
    assert "net_rx_bps" not in out and "net_tx_bps" not in out


def test_after_priming_the_first_real_sample_has_the_rates():
    """Real readings of this computer: ``prime`` takes what CPU and network rates are computed from."""
    s = HostSampler()
    s.prime()
    time.sleep(1.0)
    out = s.sample()
    assert {"cpu", "net_rx_bps", "net_tx_bps"} <= set(out)



def test_real_mounts_leave_out_read_only_images_and_apple_helper_volumes():
    """The real mounts of this computer. A read-only image is full by construction and would always look critical."""
    paths = [m["path"] for m in HostSampler().sample().get("mounts", [])]
    assert all(p == "/" or not os.statvfs(p).f_flag & os.ST_RDONLY for p in paths), paths
    if platform.system() == "Darwin":
        assert "/" in paths  # the sealed system volume is read-only and stands for the main disk
        assert not [p for p in paths if p == "/Volumes/Recovery" or p.startswith("/System/Volumes/")], paths


class _Stat:
    def __init__(self, blocks, ro=False):
        self.f_blocks, self.f_frsize, self.f_bfree = blocks, 1, blocks // 2
        self.f_flag = os.ST_RDONLY if ro else 0


def test_linux_read_only_mounts_are_left_out_but_the_root_is_kept(monkeypatch):
    """Mounting images needs root, so the mount table and statvfs are given here."""
    s = _linux(monkeypatch)
    table = "/dev/a / ext4 ro 0 0\n/dev/b /data ext4 rw 0 0\n/dev/loop0 /media/iso iso9660 ro 0 0"
    monkeypatch.setattr(s, "_read", lambda p: table if p == "/proc/mounts" else (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(s, "_statvfs", lambda p: _Stat(1000, ro=p != "/data"))
    monkeypatch.setattr(s, "_st_dev", lambda p: p)
    assert [m["path"] for m in s.sample()["mounts"]] == ["/", "/data"]


@pytest.mark.parametrize(("root_blocks", "expected"), [(1000, ["/", "/Volumes/usb"]),
                                                       (400, ["/", "/System/Volumes/Data", "/Volumes/usb"])])
def test_macos_data_volume_is_listed_only_if_the_root_does_not_stand_for_it(monkeypatch, root_blocks, expected):
    """Another disk layout than this Mac's cannot be made here, so ``df`` and statvfs are given."""
    paths = ["/", "/System/Volumes/Data", "/System/Volumes/Hardware", "/Volumes/Recovery", "/Volumes/usb"]
    table = "Filesystem 1024-blocks Used Available Capacity iused ifree %iused Mounted on\n" + "\n".join(
        f"/dev/disk{i} 1 1 1 1% 1 1 1% {p}" for i, p in enumerate(paths))
    monkeypatch.setattr(host_metrics.platform, "system", lambda: "Darwin")
    s = HostSampler()

    def run(argv):
        if argv[0] == "df":
            return table
        raise RuntimeError(argv[0])
    monkeypatch.setattr(s, "_run", run)
    monkeypatch.setattr(s, "_statvfs", lambda p: _Stat(root_blocks if p == "/" else 1000, ro=p == "/"))
    monkeypatch.setattr(s, "_st_dev", lambda p: p)
    assert [m["path"] for m in s.sample()["mounts"]] == expected
