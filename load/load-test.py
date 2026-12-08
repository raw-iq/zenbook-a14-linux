#!/usr/bin/env python3
"""Load test: does the Zenbook A14 reset under sustained or bursty full load?

Runs on the Pi from a copy of this repository under /srv/bench, as root, and reaches the laptop
over SSH at 10.42.0.2 (the bench's USB network) with the Pi's own key. Every measurement leaves
the laptop as it is taken: a sampler started on the laptop prints one sample a second and a
second connection streams the kernel log, and the Pi writes both as they arrive. A reset is
when both streams stop and the laptop answers SSH again with a new boot ID.

Commands:
  run [--phase P]... [--minutes N] [--freq F | --floor F --cap F] [--note TEXT]
                                                   run the phases (all but idle by default)
                                                   and write /srv/bench/load/<UTC time>/; F
                                                   is min, max or kHz: --floor sets
                                                   scaling_min_freq, --cap scaling_max_freq,
                                                   --freq both
  run ... --uptime S                               start the first phase when the laptop
                                                   has been up S seconds (rebooting it first
                                                   if it has been up longer)
  run ... --idle wfi                               disable every cpuidle state but state 0
                                                   (WFI) on every CPU for the run
  run ... --idle wfi --idle-cpus LIST              the same, only on the CPUs listed (a
                                                   kernel CPU list such as 0-5,12)
  run ... --latency US                             hold the CPU latency limit at US
                                                   microseconds for the run
  run ... --cmdline "ARGS"                         boot the laptop with ARGS added to its
                                                   kernel command line (a GRUB drop-in) for
                                                   the test; a qcom_q6v5_pas.late_boot list
                                                   makes the run start those remoteprocs
  repeat --times N [run options]                   the same run N times in one run directory
  sweep --phase P --minutes N --floor F1,F2,... [--cap C] [--note TEXT]
                                                   run one phase once per floor, in one run
                                                   directory
  report DIR                                       print the summary of a run directory again
  pmic                                             print the PMIC's power-on and reset record

Every run also has the laptop's netconsole send each kernel message over UDP to the Pi
(netconsole.log), copies the devcoredump data to the run directory when a remoteproc crashes
(dumps/; firmware memory, kept on the Pi), and with --tzlog reads TZ's diagnostic log in
stages at the start and after every reset (tzlog-<boot id>.bin; kept on the Pi). --tzlog
classify stops after the stage that says where the log's address is, before the log is read.
--tzlog copy ADDRESS never reads the log in place: it has TZ copy the log of the boot before
to the buffer at ADDRESS when the laptop starts, and reads the buffer after every reset and
reboot (tzlog-<ID of the boot before>.bin).

The same file runs on the laptop (sent over SSH on standard input) as the sampler, the load and
the PMIC reader, the cpufreq reader and writer, the cpuidle reader and writer, the power
domain idle state reader, the CPU latency limit holder, the netconsole setup, the TZ log
reader, the command line and module parameter reader and the late remoteproc starter.
"""

import argparse
import collections
import csv
import datetime
import hashlib
import json
import mmap
import os
import signal
import socket
import statistics
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

BENCH = Path("/srv/bench")
RUNS = BENCH / "load"
PI_KEY = BENCH / "test-install" / "id_ed25519"
SETTINGS = Path("/etc/bench-settings/settings.json")
LAPTOP = "10.42.0.2"

PHASES = {"cpu": "CPU sustained", "bursts": "CPU bursts", "gpu": "GPU",
          "cpu+gpu": "CPU and GPU together", "idle": "Idle"}
ALL_PHASES = ["cpu", "bursts", "gpu", "cpu+gpu"]   # the phases run without --phase
IDLE = 120          # seconds idle after each phase
STALL = 5           # seconds without a sample before the streams count as stopped
WAIT_SSH = 300      # seconds to wait for SSH after the streams stop
REBOOT_WAIT = 600   # seconds for an --uptime reboot to stop the streams and come back
BURST = 2           # seconds of full load, then as many idle, in the bursts phase
PACKAGES = ("stress-ng", "vkmark")
STRESS = ["stress-ng", "--cpu", "0", "--cpu-method", "matrixprod", "--quiet"]
COLUMNS = ["time", "phase", "boot_id", "uptime_s", "load1"]
CPUFREQ = Path("/sys/devices/system/cpu/cpufreq")
CPUS = Path("/sys/devices/system/cpu")      # cpuN/cpuidle/stateM/{name,disable,usage}
GENPD = Path("/sys/kernel/debug/pm_genpd")  # <domain>/idle_states and idle_states_desc
DOMAINS = ("power-domain-system", "power-domain-cpu-cluster*")   # the domains counted
LATENCY = Path("/dev/cpu_dma_latency")      # the CPU latency QoS limit, a 32-bit microseconds
WATCHDOG = Path("/sys/class/watchdog/watchdog0/bootstatus")
FREQ_SLACK = 0.01   # a policy more than 1 % below its floor or above its cap has left them
FREQ_SETTLE = 5     # seconds for written cpufreq limits to take effect
FREQ_LIST = 10      # departures from the limits listed per phase in the summary
DOMAIN_EVERY = 10   # seconds between the domain idle state readings streamed during a run
NETCONSOLE = Path("/sys/kernel/config/netconsole")
NETCONSOLE_TARGET = "load"
NETCONSOLE_PORT = 6666
CONSOLE_LEVEL = 8   # the console log level for the run: every message reaches netconsole
PRINTK = Path("/proc/sys/kernel/printk")
ARP = Path("/proc/net/arp")
KMSG = Path("/dev/kmsg")
NETCONSOLE_LINES = 20   # netconsole lines shown under a reset
DEVCD = Path("/sys/class/devcoredump")
CRASH = "crash detected in "    # remoteproc_core.c: "crash detected in %s: type %s"
DUMP_TRIES = 10     # devcoredump listings after a crash, DUMP_GAP seconds apart
DUMP_GAP = 0.5
REMOTEPROCS = ("soccp", "adsp", "cdsp")    # the remoteprocs the A14 device tree starts
AVAILABLE = " is available"     # remoteproc_core.c: "%s is available"
TZ_LINES = 20       # TZ log ring buffer lines shown under a reset
GRUB_DROPIN = "/etc/default/grub.d/a14-load.cfg"    # the --cmdline drop-in on the laptop
MODULES = Path("/sys/module")       # <module>/parameters/<parameter>
VETOES = Path("/sys/kernel/debug/cpuidle_psci_domain/vetoes")   # the CPU PM domain vetoes
QCOM_STATS = Path("/sys/kernel/debug/qcom_stats")     # sleep counters the firmware keeps
STATS_SHOWN = ("apss", "cxsd", "aosd", "ddr", "cdsp", "adsp", "soccp")  # in the summary
VETO_REASONS = ("ipi", "history", "bias")
PLATFORM = Path("/sys/bus/platform/devices")    # <device>/state_synced, <device>/of_node
PROVIDER_CELLS = ("#interconnect-cells", "#clock-cells", "#power-domain-cells")
REMOTEPROC = Path("/sys/class/remoteproc")      # remoteprocN/{name,state}
LATE_PARAM = ("qcom_q6v5_pas", "late_boot")     # the remoteprocs the kernel leaves unstarted
LATE_BY = 90        # uptime in seconds at which a late remoteproc starts whatever is pending
LATE_WAIT = 150     # seconds the late start may take on the laptop
STATES = ("cluster-cl4", "cluster-cl5", "cluster-ss1", "cluster-ss3")    # reported if listed
DT_BASE = Path("/sys/firmware/devicetree/base")     # the tree the kernel booted
WATCH_PARAMS = ("cpuidle.governor", "cpuidle_psci_domain.veto", "qcom_q6v5_pas.keep_proxy",
                "qcom_q6v5_pas.pwr_state", "qcom_q6v5_pas.late_boot")   # read on every boot
USB_GAP = 40        # seconds without a dwc2 line before one starts a laptop boot cycle
USB_LOG = ["journalctl", "-k", "-f", "-n", "0", "-o", "short-iso-precise"]
TAIL_COLUMNS = ["temp_cpu_c", "temp_gpu_c", "temp_other_c", "bat_voltage_v", "bat_current_a",
                "bat_power_w", "bat_capacity", "ac_online"]


def utc():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# On the laptop: the sampler and the load

def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def number(path, scale):
    try:
        return int(read(path)) / scale
    except (TypeError, ValueError):
        return None


def zone_group(kind):
    """The group of a thermal zone type: cpu, gpu or other."""
    for group in ("cpu", "gpu"):
        if kind.startswith(group):
            return group
    return "other"


def laptop_sample():
    policies = sorted(Path("/sys/devices/system/cpu/cpufreq").glob("policy*"),
                      key=lambda p: int(p.name[6:]))
    temps = {}
    for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
        kind, temp = read(zone / "type"), number(zone / "temp", 1000)
        if kind is not None and temp is not None:
            group = zone_group(kind)
            temps[group] = max(temps.get(group, temp), temp)
    battery, ac = None, 0
    for supply in sorted(Path("/sys/class/power_supply").iterdir()):
        kind = read(supply / "type")
        if kind == "Battery" and battery is None:
            battery = supply
        elif kind in ("Mains", "USB") and read(supply / "online") == "1":
            ac = 1
    bat = {}
    if battery is not None:
        bat = {"voltage": number(battery / "voltage_now", 1e6),
               "current": number(battery / "current_now", 1e6),
               "power": number(battery / "power_now", 1e6),
               "capacity": number(battery / "capacity", 1)}
    return {"boot": read("/proc/sys/kernel/random/boot_id"),
            "uptime": float(read("/proc/uptime").split()[0]),
            "load": float(read("/proc/loadavg").split()[0]),
            "freq": {p.name: number(p / "scaling_cur_freq", 1000) for p in policies},
            "temp": temps, "bat": bat, "ac": ac}


def laptop_sampler():
    while True:
        print(json.dumps(laptop_sample()), flush=True)
        time.sleep(1 - time.time() % 1)


def policy_paths():
    return sorted(CPUFREQ.glob("policy*"), key=lambda p: int(p.name[6:]))


def laptop_freq_read():
    """{policy: {"min", "max", "available", "min_now", "max_now"}} in kHz, from cpufreq."""
    out = {}
    for policy in policy_paths():
        out[policy.name] = {
            "min": int(read(policy / "cpuinfo_min_freq")),
            "max": int(read(policy / "cpuinfo_max_freq")),
            "available": [int(f) for f in (read(policy / "scaling_available_frequencies")
                                           or "").split()],
            "min_now": int(read(policy / "scaling_min_freq")),
            "max_now": int(read(policy / "scaling_max_freq"))}
    return out


def laptop_freq(argv):
    """`_freq read`, or `_freq set policy0=MIN:MAX,...` (kHz; root), then print the reading."""
    wanted = {}
    if argv[:1] == ["set"]:
        for item in argv[1].split(","):
            name, _, limits = item.partition("=")
            low, high = (int(v) for v in limits.split(":"))
            wanted[name] = [low, high]
            policy = CPUFREQ / name
            # scaling_min_freq above scaling_max_freq is refused, so the order depends on the
            # current maximum
            order = [("scaling_max_freq", high), ("scaling_min_freq", low)]
            if low <= int(read(policy / "scaling_max_freq")):
                order.reverse()
            for file, khz in order:
                (policy / file).write_text(str(khz))
    # A write takes effect from a work item (the cpufreq QoS notifier), so wait for it
    deadline = time.monotonic() + FREQ_SETTLE
    while True:
        reading = laptop_freq_read()
        if (time.monotonic() > deadline
                or all([reading[p]["min_now"], reading[p]["max_now"]] == v
                       for p, v in wanted.items())):
            break
        time.sleep(0.1)
    print(json.dumps(reading), flush=True)
    return 0


def laptop_idle_read():
    """{"boot", "cpus": {cpu: {state: {"name", "disable", "usage"}}}, "groups": {policy:
    [CPU numbers]}} from cpuidle and the cpufreq policies' related_cpus; CPUs without cpuidle
    states are left out."""
    cpus = {}
    for cpu in sorted(CPUS.glob("cpu[0-9]*"), key=lambda p: int(p.name[3:])):
        states = sorted((cpu / "cpuidle").glob("state[0-9]*"), key=lambda p: int(p.name[5:]))
        if states:
            cpus[cpu.name] = {state.name: {"name": read(state / "name"),
                                           "disable": int(read(state / "disable")),
                                           "usage": int(read(state / "usage"))}
                              for state in states}
    groups = {policy.name: [int(n) for n in (read(policy / "related_cpus") or "").split()]
              for policy in sorted((CPUS / "cpufreq").glob("policy*"),
                                   key=lambda p: int(p.name[6:]))}
    return {"boot": read("/proc/sys/kernel/random/boot_id"), "cpus": cpus, "groups": groups}


def laptop_idle(argv):
    """`_idle read`, or `_idle set cpu0/state1=1,...` (root), then print the reading."""
    if argv[:1] == ["set"]:
        for item in argv[1].split(","):
            where, _, value = item.partition("=")
            cpu, _, state = where.partition("/")
            (CPUS / cpu / "cpuidle" / state / "disable").write_text(value)
    print(json.dumps(laptop_idle_read()), flush=True)
    return 0


def genpd_table(text):
    """The rows of a pm_genpd table (a header line, then one line per state) as dicts of the
    header's columns."""
    lines = [line.split() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return []
    head = lines[0]
    return [dict(zip(head, row)) for row in lines[1:] if len(row) >= len(head)]


def laptop_genpd_read():
    """{"boot", "domains": {domain: {state: {"name", "usage", "rejected"}}}} from the
    pm_genpd debugfs of the system and cluster domains."""
    domains = {}
    for pattern in DOMAINS:
        for folder in sorted(GENPD.glob(pattern)):
            names = {row["State"]: row.get("Name", "?")
                     for row in genpd_table(read(folder / "idle_states_desc"))}
            domains[folder.name] = {row["State"]: {"name": names.get(row["State"], "?"),
                                                   "usage": int(row["Usage"]),
                                                   "rejected": int(row["Rejected"]),
                                                   "time_ms": int(row.get("Time(ms)", 0))}
                                    for row in genpd_table(read(folder / "idle_states"))}
    if not domains:
        raise SystemExit(f"no {' or '.join(DOMAINS)} under {GENPD}")
    out = {"boot": read("/proc/sys/kernel/random/boot_id"), "domains": domains}
    vetoes = veto_table(read(VETOES))
    if vetoes:
        out["vetoes"] = vetoes
    stats = qcom_stats(QCOM_STATS)
    if stats:
        out["stats"] = stats
    return out


def stats_entry(text):
    """{"count", "duration"} of one qcom_stats file ("Count: N" ... "Accumulated Duration: N"),
    or None for a file in another format."""
    fields = {}
    for line in (text or "").splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    try:
        return {"count": int(fields["Count"]), "duration": int(fields["Accumulated Duration"])}
    except (KeyError, ValueError):
        return None


def qcom_stats(folder):
    """{name: {"count", "duration"}} of the qcom_stats sleep counters (the firmware's own
    counts of subsystem and system sleeps); {} without them."""
    out = {}
    if not Path(folder).is_dir():
        return out
    for path in sorted(Path(folder).iterdir()):
        entry = stats_entry(read(path))
        if entry is not None:
            out[path.name] = entry
    return out


def veto_table(text):
    """{domain: {reason: count}} of the vetoes file ("<domain> ipi N history N bias N" per
    line); {} without one."""
    out = {}
    for line in (text or "").splitlines():
        words = line.split()
        if len(words) >= 3 and len(words) % 2 == 1:
            try:
                out[words[0]] = {words[n]: int(words[n + 1]) for n in range(1, len(words), 2)}
            except ValueError:
                continue
    return out


def laptop_genpd(argv):
    """`_genpd` (root): print the domain idle state reading; `_genpd S`: print one every S
    seconds until the line cannot be written (the SSH connection is gone)."""
    if not argv:
        print(json.dumps(laptop_genpd_read()), flush=True)
        return 0
    try:
        while True:
            print(json.dumps(laptop_genpd_read()), flush=True)
            time.sleep(float(argv[0]))
    except (BrokenPipeError, OSError):
        return 0


def netconsole_settings(dev, local_ip, remote_ip, remote_mac, port):
    """The configfs attributes of the netconsole target, in the order they are written; no
    remote_mac leaves the kernel's default (broadcast)."""
    settings = [("dev_name", dev), ("local_ip", local_ip), ("remote_ip", remote_ip)]
    if remote_mac:
        settings.append(("remote_mac", remote_mac))
    return settings + [("remote_port", str(port))]


def arp_entry(table, address):
    """(interface, MAC) of address in /proc/net/arp, or None."""
    for line in table.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 6 and fields[0] == address and fields[3] != "00:00:00:00:00:00":
            return fields[5], fields[3]
    return None


def laptop_netconsole(argv):
    """`_netconsole on REMOTE_IP PORT LEVEL` (root): load netconsole, point the configfs target
    at REMOTE_IP:PORT through the interface that reaches it and set the console log level to
    LEVEL; `_netconsole off LEVEL`: disable and remove the target and set the level to LEVEL.
    Prints {"boot", "level_before", "level", "settings" or "error"}."""
    out = {"boot": read("/proc/sys/kernel/random/boot_id"),
           "level_before": int((read(PRINTK) or "0").split()[0])}
    target = NETCONSOLE / NETCONSOLE_TARGET
    try:
        if argv[0] == "on":
            remote_ip, port, level = argv[1], int(argv[2]), argv[3]
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect((remote_ip, port))
            local_ip = probe.getsockname()[0]
            probe.close()
            found = arp_entry(read(ARP) or "", remote_ip)
            if found is None:
                raise OSError(f"no ARP entry for {remote_ip}")
            dev, mac = found
            loaded = subprocess.run(["modprobe", "netconsole"], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
            if loaded.returncode != 0:
                raise OSError(f"modprobe netconsole: {loaded.stdout.strip()}")
            if not target.is_dir():
                target.mkdir()
            elif read(target / "enabled") == "1":
                (target / "enabled").write_text("0")
            settings = netconsole_settings(dev, local_ip, remote_ip, mac, port)
            for name, value in settings:
                (target / name).write_text(value)
            (target / "enabled").write_text("1")
            out["settings"] = dict(settings)
            out["enabled"] = read(target / "enabled") == "1"
        else:
            level = argv[1]
            if target.is_dir():
                if read(target / "enabled") == "1":
                    (target / "enabled").write_text("0")
                target.rmdir()
        PRINTK.write_text(level)
        out["level"] = int(read(PRINTK).split()[0])
        if argv[0] == "on":
            # with no newline the record stays open and reaches no reader until the next one
            KMSG.write_text(f"load-test: netconsole to {remote_ip}:{port}\n")
    except (OSError, IndexError, ValueError) as error:
        out["error"] = str(error)
    print(json.dumps(out), flush=True)
    return 0


def laptop_latency(us, beat=1.0):
    """`_latency US` (root): hold the CPU latency limit at US microseconds while this runs.
    Prints {"requested_us", "now_us"} and then a line every beat seconds; the limit is held
    until a line cannot be written (the SSH connection is gone) or a signal ends it."""
    def stop(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    with open(LATENCY, "r+b", buffering=0) as holder:
        holder.write(struct.pack("i", us))
        with open(LATENCY, "rb") as current:
            now = struct.unpack("i", current.read(4))[0]
        try:
            print(json.dumps({"requested_us": us, "now_us": now}), flush=True)
            while True:
                time.sleep(beat)
                print("held", flush=True)
        except (BrokenPipeError, OSError):
            return 0


def tree_hash(root):
    """sha256 over a device tree in sysfs (path and contents of every property, in order),
    leaving out /chosen, where the boot loader writes per-boot values."""
    digest = hashlib.sha256()
    root = Path(root)
    for folder, dirs, files in os.walk(root):
        dirs.sort()
        rel = Path(folder).relative_to(root)
        if rel.parts[:1] == ("chosen",):
            dirs[:] = []
            continue
        for name in sorted(files):
            digest.update(f"{rel / name}\0".encode())
            try:
                digest.update((Path(folder) / name).read_bytes())
            except OSError:
                digest.update(b"?")
    return digest.hexdigest()


def file_hash(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def laptop_params(names):
    """`_params MODULE.PARAMETER...`: print the boot's command line, the hash of the device
    tree it booted, the hash of its /boot/dtb file and what each module parameter (and those of
    WATCH_PARAMS) reads in /sys/module (null where there is no such file)."""
    names = list(dict.fromkeys([*names, *WATCH_PARAMS]))
    params, no_entry = {}, []
    for name in names:
        module, _, param = name.partition(".")
        params[name] = read(MODULES / module / "parameters" / param)
        if params[name] is None and not (MODULES / module).is_dir():
            no_entry.append(name)
    release = os.uname().release
    print(json.dumps({"boot": read("/proc/sys/kernel/random/boot_id"),
                      "cmdline": read("/proc/cmdline"), "params": params,
                      "no_entry": no_entry, "release": release,
                      "tree": tree_hash(DT_BASE) if DT_BASE.is_dir() else None,
                      "dtb_file": file_hash(f"/boot/dtb-{release}")}), flush=True)
    return 0


def provider_states():
    """{device: synced} of the platform devices whose driver has a sync_state (they have a
    state_synced file) and whose device tree node provides interconnects, clocks or power
    domains."""
    out = {}
    for device in sorted(PLATFORM.iterdir()) if PLATFORM.is_dir() else []:
        synced = read(device / "state_synced")
        if synced is not None and any((device / "of_node" / cells).exists()
                                      for cells in PROVIDER_CELLS):
            out[device.name] = synced == "1"
    return out


def late_decision(providers, uptime, by):
    """Why a late remoteproc starts now ("providers synced" or "uptime BY s"), or None to wait;
    and the providers still pending."""
    pending = sorted(name for name, synced in providers.items() if not synced)
    if not pending:
        return "providers synced", pending
    if uptime >= by:
        return f"uptime {by} s", pending
    return None, pending


def laptop_late(names, by, tick=1.0):
    """`_late NAME,... BY` (root): wait until every interconnect, clock and power domain
    provider has synced its state, or until the laptop has been up BY seconds, then start each
    named remoteproc that is offline. Prints what it did."""
    while True:
        uptime = float(read("/proc/uptime").split()[0])
        providers = provider_states()
        why, pending = late_decision(providers, uptime, by)
        if why:
            break
        time.sleep(tick)
    started = {}
    for proc in sorted(REMOTEPROC.glob("remoteproc*")):
        name = read(proc / "name")
        if name not in names:
            continue
        before = read(proc / "state")
        entry = {"before": before}
        if before == "offline":
            try:
                (proc / "state").write_text("start")
            except OSError as error:
                entry["error"] = str(error)
        entry["after"] = read(proc / "state")
        started[name] = entry
    print(json.dumps({"boot": read("/proc/sys/kernel/random/boot_id"), "uptime_s": uptime,
                      "because": why, "pending": pending, "providers": len(providers),
                      "remoteprocs": started}), flush=True)
    return 0


def laptop_pmic():
    """Print the PON log SDAMs of the PMIC as JSON, read through its regmap in debugfs (root)."""
    out = {"boot": read("/proc/sys/kernel/random/boot_id")}
    compatible = (read(PMIC_COMPATIBLE) or "").split("\0")
    if PMIC_NAME not in compatible:
        out["error"] = f"{PMIC_COMPATIBLE} is {compatible}, not {PMIC_NAME}"
    else:
        try:
            out["raw"] = read_regmap(PMIC_REGMAP, PON_LOG_SDAMS, PON_LOG_FIRST, PON_LOG_LAST)
        except (OSError, ValueError) as error:
            out["error"] = f"{PMIC_REGMAP}: {error}"
    print(json.dumps(out), flush=True)
    return 0


def map_phys(path, address, size, data):
    """size bytes at physical address, from a mapping of path (/dev/mem) read in aligned
    32-bit words: device memory takes no wider or unaligned loads. With data, the mapping is
    writable and data is written first, the same way. A read() of /dev/mem cannot reach IMEM:
    arm64 refuses it outside the linear map (valid_phys_addr_range)."""
    if address % 4 or size % 4:
        raise ValueError(f"0x{address:x} + 0x{size:x} is not 32-bit aligned")
    page = mmap.PAGESIZE
    base = address - address % page
    length = -(-(address + size - base) // page) * page
    fd = os.open(path, (os.O_RDWR if data else os.O_RDONLY) | os.O_SYNC)
    try:
        with mmap.mmap(fd, length, mmap.MAP_SHARED,
                       mmap.PROT_READ | (mmap.PROT_WRITE if data else 0), offset=base) as mapped:
            words = memoryview(mapped).cast("I")
            try:
                first = (address - base) // 4
                if data:
                    for n, word in enumerate(struct.unpack(f"<{size // 4}I", data)):
                        words[first + n] = word
                values = [words[n] for n in range(first, first + size // 4)]
            finally:
                words.release()
    finally:
        os.close(fd)
    return struct.pack(f"<{len(values)}I", *values)


def read_phys(path, address, size):
    """size bytes at physical address (see map_phys)."""
    return map_phys(path, address, size, None)


def write_phys(path, address, data):
    """Write data at physical address and return what reads back there (see map_phys)."""
    return map_phys(path, address, len(data), data)


def system_ram(first, last, iomem):
    """Whether a System RAM range of iomem (the text of /proc/iomem as root reads it) holds
    any address from first to last."""
    for line in iomem.splitlines():
        span, _, name = line.partition(" : ")
        if name.strip() == "System RAM":
            start, end = (int(bound, 16) for bound in span.strip().split("-"))
            if first <= end and start <= last:
                return True
    return False


def tz_classify(address, iomem, reserved):
    """Where a physical address is, with no memory read: {"where": "carve-out", "name": node}
    if a reg range of a node in reserved (the device tree's reserved-memory directory) holds
    it, else {"where": "System RAM"} if a System RAM range of iomem (the text of /proc/iomem as
    root reads it) does, else {"where": "neither"}."""
    address_cells, size_cells = (int.from_bytes((reserved / name).read_bytes(), "big")
                                 for name in ("#address-cells", "#size-cells"))
    split, width = 4 * address_cells, 4 * (address_cells + size_cells)
    for node in sorted(reserved.iterdir()):
        reg = node / "reg"
        if not reg.is_file():
            continue
        data = reg.read_bytes()
        for at in range(0, len(data) - width + 1, width):
            start = int.from_bytes(data[at:at + split], "big")
            if start <= address < start + int.from_bytes(data[at + split:at + width], "big"):
                return {"where": "carve-out", "name": node.name}
    return {"where": "System RAM" if system_ram(address, address, iomem) else "neither"}


def tz_stages(pointer, page):
    """The stages that read the TZ log area at pointer, as (stage, address, bytes): the first
    word, the rest of the tzdbg_t header, then the rest of the area (the tables and the ring
    buffer) one page of memory at a time."""
    header = 4 * len(TZ_HEADER)
    yield "first word", pointer, 4
    yield "header", pointer + 4, header - 4
    at, end, n = pointer + header, pointer + TZ_LOG_SIZE, 1
    while at < end:
        stop = min(end, at - at % page + page)
        yield f"page {n}", at, stop - at
        at, n = stop, n + 1


def tz_copy_stages(address, page, read):
    """The stages of --tzlog copy for the buffer at address, as (stage, address, bytes) for a
    read and (stage, address, bytes, the bytes to write) for a write: with read, the buffer
    as tz_stages reads an area; then the buffer filled with the pattern, the buffer's address
    written to IMEM low word first, and last the word that arms the copy."""
    if read:
        yield from tz_stages(address, page)
    yield "fill", address, TZ_LOG_SIZE, struct.pack("<I", TZ_COPY_PATTERN) * (TZ_LOG_SIZE // 4)
    for n in range(TZ_COPY_ADDRESS_WORDS):
        yield (f"address bits {32 * n} to {32 * n + 31}", TZ_COPY_ADDRESS + 4 * n, 4,
               struct.pack("<I", address >> 32 * n & 0xffffffff))
    yield "arm", TZ_COPY_ARM, 4, struct.pack("<I", TZ_COPY_HLOS)


def laptop_tzlog(mode, acks):
    """The staged TZ log reader (root). Each stage is one JSON line, printed and appended to
    TZ_STAGES with fsync, and the next stage is done only once a line has come on acks (the
    Pi has the stage's line). A stage that fails says so in its line and ends the read. A
    line names the stage after it ("next"), so whoever holds the last line knows which stage
    did not report. mode is the words after _tzlog:
    none: the pointer word (0 ends the read), where the address it holds is (tz_classify),
    then tz_stages;
    classify: the same up to the classification;
    copy ADDRESS fill or copy ADDRESS read: a check of the buffer address that touches no
    memory (where it is; page aligned and no part of it in System RAM, or the read ends),
    then tz_copy_stages, with the buffer read first for read. A write stage says whether
    what it wrote reads back ("kept"), and for a single word what it wrote and what reads
    back."""
    boot = read("/proc/sys/kernel/random/boot_id")
    ahead = [("check", int(mode[1], 16), 0)] if mode[:1] == ["copy"] else [
        ("pointer", TZ_LOG_POINTER, 4)]
    while ahead:
        stage, address, size, *write = ahead.pop(0)
        line = {"boot": boot, "stage": stage, "address": address}
        try:
            if stage == "check":
                iomem = IOMEM.read_text()
                line.update(tz_classify(address, iomem, RESERVED))
                if address % mmap.PAGESIZE:
                    raise ValueError("the buffer address is not page aligned")
                if system_ram(address, address + TZ_LOG_SIZE - 1, iomem):
                    raise ValueError(f"{IOMEM} has the buffer inside System RAM")
                ahead = list(tz_copy_stages(address, mmap.PAGESIZE, mode[2] == "read"))
            elif stage == "classify":
                line.update(tz_classify(address, IOMEM.read_text(), RESERVED))
                if mode != ["classify"]:
                    ahead = list(tz_stages(address, mmap.PAGESIZE))
            elif stage == "pointer":
                line["pointer"] = struct.unpack("<I", read_phys(DEVMEM, address, size))[0]
                if line["pointer"]:
                    ahead = [("classify", line["pointer"], 0)]
            elif write:
                back = write_phys(DEVMEM, address, write[0])
                line["kept"] = back == write[0]
                if size == 4:
                    line["wrote"], line["reads"] = struct.unpack("<2I", write[0] + back)
            else:
                line["raw"] = read_phys(DEVMEM, address, size).hex()
        except (OSError, ValueError) as error:
            line["error"] = str(error)
            ahead = []
        if ahead:
            line["next"] = list(ahead[0][:2])
        text = json.dumps(line)
        print(text, flush=True)
        fd = os.open(TZ_STAGES, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (text + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        if ahead and not acks.readline():
            break       # the Pi is gone: do no more
    return 0


def read_regmap(path, bases, first, last):
    """{"0x<address>": "<hex bytes>"} of registers base + first to base + last for each base.

    A regmap's debugfs `registers` file has one fixed-width line per register ("7445: 01"), so
    register n starts at byte n * width; every line read is checked against its address.
    """
    raw = {}
    with open(path, "rb") as registers:
        width = len(registers.readline())
        for base in bases:
            registers.seek((base + first) * width)
            values = []
            for address in range(base + first, base + last + 1):
                where, _, value = registers.readline().decode().partition(":")
                if int(where, 16) != address:
                    raise ValueError(f"line for 0x{address:04x} reads 0x{where}")
                values.append(int(value, 16))
            raw[f"0x{base + first:04x}"] = bytes(values).hex()
    return raw


def laptop_load(kind, seconds, device):
    """Run one phase's load for seconds; the bursts phase stops and continues stress-ng."""
    def stop(*_):
        raise SystemExit(1)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
             "start_new_session": True}
    children = []
    try:
        if kind in ("cpu", "bursts", "cpu+gpu"):
            children.append(subprocess.Popen(STRESS, **quiet))
        if kind in ("gpu", "cpu+gpu"):
            children.append(subprocess.Popen(["vkmark", "--winsys", "headless", "--run-forever",
                                              "-D", device], **quiet))
        print(f"started {' and '.join(c.args[0] for c in children) or 'no load'}",
              flush=True)
        deadline, running = time.monotonic() + seconds, True
        while (left := deadline - time.monotonic()) > 0:
            time.sleep(min(BURST, left))
            if kind == "bursts" and left > BURST:
                running = not running
                os.killpg(children[0].pid, signal.SIGCONT if running else signal.SIGSTOP)
            for child in children:
                if child.poll() is not None:
                    print(f"{child.args[0]} exited with {child.returncode}", flush=True)
                    return 1
        print("finished", flush=True)
        return 0
    finally:
        for child in children:
            for sig in (signal.SIGCONT, signal.SIGTERM):
                try:
                    os.killpg(child.pid, sig)
                except ProcessLookupError:
                    pass
            try:
                child.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)


# The PMIC's power-on (PON) event log
#
# The A14's main PMIC is a PMK8850 at SPMI bus 0, SID 0 (Linux arch/arm64/boot/dts/qcom/
# pmk8850.dtsi: pmic@0, compatible "qcom,pmk8850"). Its PON block (pon@1300 "hlos" and 0x800
# "pbs", compatible "qcom,pmk8350-pon") is Gen3: peripheral subtypes 0x09 and 0x08 (Linux
# drivers/input/misc/pm8941-pwrkey.c, PON_SUBTYPE_GEN3_HLOS and _PBS). Gen3 keeps no power-on or
# power-off reason registers (Qualcomm's downstream drivers/input/misc/qpnp-power-on.c: "PON_GEN3
# does not have PON/POFF reason registers"). The PMIC instead logs every power-on and reset with
# its trigger, type and fault reasons in a FIFO in SDAM memory, which Qualcomm's downstream
# drivers/soc/qcom/pmic-pon-log.c (GPL-2.0, as in the SM8550 and SM8750 Android kernels) reads
# and decodes. The register offsets, the entry format, the parse and every name below come from
# pmic-pon-log.c unless noted. SDAM n is at 0x7000 + n * 0x100 (pmk8850.dtsi: SDAM 2 is
# nvram@7100), and the PON log is in SDAM 5 and 6: Valve's U-Boot for its PMK8550 board
# (board/qualcomm/deckard/pmk8550.c) reads it at SDAM05_BASE_ADDR 0x7400 and 0x7400 + 0x100.
# The kernel has no SPMI debugfs, so the laptop reads the SDAMs through the PMIC's regmap.

PMIC_NAME = "qcom,pmk8850"
PMIC_COMPATIBLE = "/sys/bus/spmi/devices/0-00/of_node/compatible"     # SPMI bus 0, SID 0
PMIC_REGMAP = "/sys/kernel/debug/regmap/0-00/registers"
PON_LOG_SDAMS = (0x7400, 0x7500)    # SDAM 5 and 6 (Valve U-Boot pmk8550.c, SDAM05_BASE_ADDR)
PON_LOG_FIRST, PON_LOG_LAST = 0x40, 0xBF    # SDAM MEM_000 to MEM_127, read as one block
REG_SDAM_COUNT = 0x45       # number of SDAMs in the log, minus one (pmic-pon-log.c)
REG_PUSH_PTR = 0x46         # offset of the next entry to write (pmic-pon-log.c)
REG_PUSH_SDAM_NUM = 0x47    # SDAM holding the next entry to write (pmic-pon-log.c)
REG_FIFO_DATA_START, REG_FIFO_DATA_END = 0x4B, 0xBF     # (pmic-pon-log.c)
FIFO_SIZE = REG_FIFO_DATA_END - REG_FIFO_DATA_START + 1

# pmic_pon_state_label
PON_STATES = ["FAULT", "PON", "POFF", "ON", "RESET", "OFF", "FAULT", "WARM_RESET"]
# enum pmic_pon_event
EV_PON_TRIGGER, EV_RESET_TRIGGER, EV_RESET_TYPE = 0x01, 0x06, 0x07
EV_WARM_RESET_COUNT, EV_FAULT_1_2, EV_FAULT_3 = 0x08, 0x09, 0x0A
EV_FUNDAMENTAL_RESET, EV_PON_SUCCESS, EV_SID1_FAULT, EV_SID13_FAULT = 0x0C, 0x0E, 0x10, 0x1C
# pmic_pon_pon_trigger_map, the SID 0 codes; the other codes there are other PMICs' charger
# inputs. The words in parentheses are from qpnp-power-on.c's qpnp_pon_reason and
# qpnp_poff_reason.
PON_TRIGGERS = {0x0084: "PS_HOLD", 0x0085: "HARD_RESET", 0x0086: "RESIN_N (reset line)",
                0x0087: "KPDPWR_N (power key)", 0x0621: "RTC_ALARM (RTC alarm expiry)",
                0x0640: "SMPL (sudden momentary power loss)"}
# pmic_pon_reset_trigger_map, the SID 0 codes; the BCL and OCP codes there name other PMICs
RESET_TRIGGERS = {0x0080: "KPDPWR_N_S2 (power key held)", 0x0081: "RESIN_N_S2 (reset line held)",
                  0x0082: "KPDPWR_N_AND_RESIN_N_S2", 0x0083: "PMIC_WATCHDOG_S2 (PMIC watchdog)",
                  0x0084: "PS_HOLD (PS_HOLD/MSM controlled shutdown)", 0x0085: "SW_RESET",
                  0x0086: "RESIN_N_DEBOUNCE", 0x0087: "KPDPWR_N_DEBOUNCE"}
RESET_TYPES = {1: "WARM_RESET", 4: "SHUTDOWN", 7: "HARD_RESET"}     # pmic_pon_reset_type_label
# pmic_pon_fault_reason1 to 3, pmic_pon_s3_reset_reason and pmic_pon_pon_pbl_status, bit 0
# first; None is a bit the source calls UNKNOWN
FAULT_REASON1 = ["GP_FAULT0", "GP_FAULT1", "GP_FAULT2", "GP_FAULT3", "MBG_FAULT",
                 "OVLO (overvoltage lockout)", "UVLO (undervoltage lockout)", "AVDD_RB"]
FAULT_REASON2 = [None, None, "PMIC_RB", "FAULT_N", "FAULT_WATCHDOG", "PBS_NACK", "RESTART_PON",
                 "OVERTEMP_STAGE3 (overtemperature)"]
FAULT_REASON3 = [f"GP_FAULT{n}" for n in range(4, 12)]
S3_RESET_REASON = [None, None, None, None, "FAULT_N", "FAULT_WATCHDOG", "PBS_NACK",
                   "KPDPWR_AND/OR_RESIN"]
PON_PBL_STATUS = [None, None, None, None, None, None, "XVDD", "DVDD"]
# pmic_pon_log_fault_panic: FAULT_REASON2 bits that are not a fault
FAULT_REASON2_NOT_FAULT = 0x48      # FAULT_N (bit 3) and RESTART_PON (bit 6)


def pon_log(raw):
    """The PON log entries (state, event, data1, data0), oldest first, from the raw SDAM bytes."""
    sdams = [bytes.fromhex(raw[f"0x{base + PON_LOG_FIRST:04x}"]) for base in PON_LOG_SDAMS]

    def reg(sdam, offset):
        return sdams[sdam][offset - PON_LOG_FIRST]
    count = reg(0, REG_SDAM_COUNT) + 1
    if count > len(sdams):
        raise ValueError(f"the log spans {count} SDAMs; {len(sdams)} are known")
    push, push_sdam = reg(0, REG_PUSH_PTR), reg(0, REG_PUSH_SDAM_NUM)
    if not REG_FIFO_DATA_START <= push <= REG_FIFO_DATA_END or push_sdam >= count:
        raise ValueError(f"unexpected log end: offset 0x{push:02x} in SDAM {push_sdam}")
    fifo = b"".join(sdams[n][REG_FIFO_DATA_START - PON_LOG_FIRST:REG_FIFO_DATA_END + 1
                             - PON_LOG_FIRST] for n in range(count))
    entries = len(fifo) // 4
    start = push_sdam * FIFO_SIZE + push - REG_FIFO_DATA_START - entries * 4
    log = []
    for n in range(entries):
        entry = tuple(fifo[(start + n * 4 + k) % len(fifo)] for k in range(4))
        if any(entry):
            log.append(entry)
    return log


def bit_names(value, names):
    if not value:
        return "none"
    return ", ".join(names[n] or f"unknown bit {n}" for n in range(8) if value >> n & 1)


def trigger_name(data, names):
    if data in names:
        return f"{names[data]} [0x{data:04X}]"
    return (f"SID {data >> 12} peripheral 0x{data >> 4 & 0xFF:02X} interrupt {data & 7}, "
            f"unknown [0x{data:04X}]")


def pon_entry_text(entry):
    """One log entry in words, after pmic_pon_log_parse_entry."""
    state, event, data1, data0 = entry
    data = data1 << 8 | data0
    where = PON_STATES[state] if state < len(PON_STATES) else f"unknown state 0x{state:02X}"
    if event == EV_PON_TRIGGER:
        text = "power-on trigger: " + trigger_name(data, PON_TRIGGERS)
    elif event == 0x02:
        text = f"OTP copy complete, last address 0x{data:04X}"
    elif event == 0x03:
        text = f"trim complete, {data} bytes"
    elif event == 0x04:
        text = "XVLO check complete"
    elif event == 0x05:
        text = f"PMICs detected, SID mask 0x{data:04X}"
    elif event == EV_RESET_TRIGGER:
        text = "reset trigger: " + trigger_name(data, RESET_TRIGGERS)
    elif event == EV_RESET_TYPE:
        text = "reset type: " + RESET_TYPES.get(data0, f"unknown ({data0})")
    elif event == EV_WARM_RESET_COUNT:
        text = f"warm reset count {data}"
    elif event == EV_FAULT_1_2:
        text = (f"FAULT_REASON1 {bit_names(data0, FAULT_REASON1)}; "
                f"FAULT_REASON2 {bit_names(data1, FAULT_REASON2)}")
    elif event == EV_FAULT_3:
        text = f"FAULT_REASON3 {bit_names(data0, FAULT_REASON3)}"
    elif event == 0x0B:
        text = f"PBS PC at fault 0x{data:04X}"
    elif event == EV_FUNDAMENTAL_RESET:
        text = (f"fundamental reset: PON_PBL_STATUS {bit_names(data1, PON_PBL_STATUS)}; "
                f"S3_RESET_REASON {bit_names(data0, S3_RESET_REASON)}")
    elif event == 0x0D:
        text = "power-on sequence start"
    elif event == EV_PON_SUCCESS:
        text = "power-on successful"
    elif event == 0x0F:
        text = "waiting on PS_HOLD"
    elif EV_SID1_FAULT <= event <= EV_SID13_FAULT:
        text = (f"PMIC SID {event - EV_SID1_FAULT + 1} FAULT_REASON1 "
                f"{bit_names(data0, FAULT_REASON1)}; FAULT_REASON2 "
                f"{bit_names(data1, FAULT_REASON2)}")
    elif event == 0x20:
        text = f"VREG check: {'VREG_FAULT' if data else 'no VREG_FAULT'}"
    else:
        text = f"unknown event 0x{event:02X}, data 0x{data:04X}"
    return f"{where} {text}"


def is_fault(entry):
    """True for an entry pmic_pon_log_fault_panic counts as a PMIC fault."""
    _, event, data1, data0 = entry
    if event == EV_FAULT_1_2 or EV_SID1_FAULT <= event <= EV_SID13_FAULT:
        return bool(data0 or data1 & ~FAULT_REASON2_NOT_FAULT)
    return event == EV_FAULT_3 and bool(data0)


def last_cycle(log):
    """The entries from after the next-to-last successful power-on through the last one: the
    power-off or reset that ended the boot before the current one, and the power-on after it."""
    done = [n for n, entry in enumerate(log) if entry[1] == EV_PON_SUCCESS]
    if not done:
        return log
    return log[done[-2] + 1 if len(done) > 1 else 0:done[-1] + 1]


def pmic_reasons(cycle):
    """The last power-off or reset in a few named lines."""
    def texts(events):
        found = [pon_entry_text(e).split(" ", 1)[1].split(": ", 1)[-1] for e in cycle
                 if e[1] in events]
        return "; ".join(found) if found else "none in the log"
    faults = [pon_entry_text(e).split(" ", 1)[1] for e in cycle if is_fault(e)]
    return {"reset trigger": texts((EV_RESET_TRIGGER,)), "reset type": texts((EV_RESET_TYPE,)),
            "faults": "; ".join(faults) if faults else "none",
            "power-on trigger": texts((EV_PON_TRIGGER,))}


def decode_pmic(reading):
    """A laptop PMIC reading as {"boot", "raw", "log", "last"} or {"boot", "error"}."""
    out = {"boot": reading.get("boot")}
    if "raw" not in reading:
        out["error"] = reading.get("error", "no reading")
        return out
    out["raw"] = reading["raw"]
    try:
        log = pon_log(reading["raw"])
    except ValueError as error:
        out["error"] = f"PON log: {error}"
        return out
    out["log"] = [pon_entry_text(entry) for entry in log]
    out["last"] = pmic_reasons(last_cycle(log))
    return out


def pmic_lines(reading, indent=""):
    lines = [f"PMIC PON log (PMK8850 SDAM 0x7400 and 0x7500), boot ID {reading.get('boot')}"]
    if "error" in reading:
        return [indent + line for line in lines + [f"  not read: {reading['error']}"]]
    lines += [f"  raw {address}: {data}" for address, data in reading["raw"].items()]
    lines.append("  log, oldest first:")
    lines += [f"    {text}" for text in reading["log"]]
    lines.append("  last power-off or reset before this boot:")
    lines += [f"    {key}: {value}" for key, value in reading["last"].items()]
    return [indent + line for line in lines]


def pmic_reading(user):
    """The decoded PMIC reading from the laptop over SSH."""
    with open(__file__, "rb") as script:
        try:
            result = subprocess.run(ssh_argv(user, "sudo python3 -I - _pmic"), stdin=script,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, timeout=60)
        except subprocess.TimeoutExpired:
            raise Failure("PMIC reading on the laptop: no answer in 60 s")
    for line in result.stdout.splitlines():
        try:
            return decode_pmic(json.loads(line))
        except (ValueError, AttributeError):
            continue
    raise Failure(f"PMIC reading on the laptop failed: {result.stdout.strip()}")


# TZ's diagnostic log
#
# Qualcomm's downstream tz_log driver (securemsm-kernel tz_log/tz_log.c, GPL-2.0) reads it: an
# IMEM word holds the 32-bit physical address of a diagnostic area that starts with struct
# tzdbg_t. The downstream glymur.dtsi has tz-log@0x14680720, reg 0x14680720 0x4000: the word is
# inside the upstream qcom,glymur-imem node at 0x14680000, and the driver maps 0x4000 bytes of
# the area. The header is ten 32-bit words; every table is found through its offset. The driver
# picks the boot table entry, the interrupt table entry and the ring position format from
# version numbers it gets from TZ through SCM calls, which the laptop cannot make; the decoder
# picks them from the offsets instead and names the layout it chose.

DEVMEM = Path("/dev/mem")
IOMEM = Path("/proc/iomem")
RESERVED = Path("/sys/firmware/devicetree/base/reserved-memory")
TZ_STAGES = Path("/var/log/a14-tzlog.jsonl")    # every stage line of the reader, on the laptop
TZ_WAIT = 60        # seconds for the whole staged read
TZ_LOG_POINTER = 0x14680720
TZ_LOG_SIZE = 0x4000
# QTEE's start-up copy: before it clears the diagnostic area at start-up, QTEE copies the old
# TZ_LOG_SIZE bytes to the buffer whose address the OS left in IMEM at TZ_COPY_ADDRESS, if the
# word at TZ_COPY_ARM is "HLOS".
TZ_COPY_ADDRESS = 0x146807b0
TZ_COPY_ADDRESS_WORDS = 2       # the address is this many 32-bit words, low word first
TZ_COPY_ARM = 0x146807b8
TZ_COPY_HLOS = 0x534f4c48
TZ_COPY_PATTERN = 0x5aa5c33c    # fills the buffer while it waits for a copy
TZ_MAGIC = 0x747a6461           # magic_num of a tzdbg_t header: a copy arrived
TZ_HEADER = ("magic_num", "version", "cpu_count", "vmid_info_off", "boot_info_off",
             "reset_info_off", "int_info_off", "ring_off", "ring_len", "wakeup_info_off")
# struct tzdbg_boot_info64_t (TZ 3.x and later): six counters, warm_jmp_addr (64-bit, at 24)
# and warm_jmp_instr (at 32), 40 bytes; struct tzdbg_boot_info_t: four counters,
# warm_jmp_addr and spare, 24 bytes
TZ_BOOT64 = ("wb_entry_cnt", "wb_exit_cnt", "pc_entry_cnt", "pc_exit_cnt", "psci_entry_cnt",
             "psci_exit_cnt")
TZ_BOOT32 = ("wb_entry_cnt", "wb_exit_cnt", "pc_entry_cnt", "pc_exit_cnt")
TZ_INT_SLOTS = 32       # TZBSP_DIAG_INT_NUM: the interrupt table has this many entries
TZ_TEXT = 0.9           # the share of printable bytes from which a ring buffer is text


def tz_header(data):
    """{field: value} of a tzdbg_t header, or None if its offsets do not fit the area."""
    if len(data) < 4 * len(TZ_HEADER):
        return None
    head = dict(zip(TZ_HEADER, struct.unpack_from(f"<{len(TZ_HEADER)}I", data)))
    cpus = head["cpu_count"]
    if not (1 <= cpus <= 64 and 4 * len(TZ_HEADER) <= head["vmid_info_off"]
            <= head["boot_info_off"] and head["boot_info_off"] + 24 * cpus
            <= head["reset_info_off"] and head["reset_info_off"] + 8 * cpus + 4
            <= head["int_info_off"] < head["ring_off"] < len(data)
            and 8 <= head["ring_off"] and head["ring_len"] > 0):
        return None
    return head


def tz_boot_table(data, head):
    """(entry layout, [{counter: value}] per CPU) of the boot table."""
    cpus, start = head["cpu_count"], head["boot_info_off"]
    if head["reset_info_off"] - start >= 40 * cpus:
        names, stride, layout = TZ_BOOT64, 40, "tzdbg_boot_info64_t"
    else:
        names, stride, layout = TZ_BOOT32, 24, "tzdbg_boot_info_t"
    return layout, [dict(zip(names, struct.unpack_from(f"<{len(names)}I", data,
                                                       start + n * stride)))
                    for n in range(cpus)]


def tz_interrupts(data, head):
    """(entry layout, {"0x<int_num> <desc>": [count per CPU]}) of the interrupt table, or
    (None, {}) if no entry size fits. An entry is int_info, avail, spare, int_num and a 16-byte
    description (24 bytes), then one counter per CPU slot: 32-bit from TZ 4.x, 64-bit before."""
    start, cpus = head["int_info_off"], head["cpu_count"]
    used = struct.unpack_from("<I", data, start - 4)[0]
    bound = min(o for o in (head["wakeup_info_off"], head["ring_off"]) if o > start)
    if not 0 < used <= TZ_INT_SLOTS:
        return None, {}
    for slots in (TZ_INT_SLOTS, used):
        stride = (bound - start) // slots
        for width, code in ((4, "I"), (8, "Q")):
            if stride > 24 and (stride - 24) % width == 0 and (stride - 24) // width >= cpus:
                table = {}
                for n in range(used):
                    at = start + n * stride
                    number = struct.unpack_from("<I", data, at + 4)[0]
                    desc = data[at + 8:at + 24].split(b"\0", 1)[0].decode("ascii", "replace")
                    table[f"0x{number:x} {desc}".strip()] = list(
                        struct.unpack_from(f"<{cpus}{code}", data, at + 24))
                return f"{stride} bytes, {width * 8}-bit counts", table
    return None, {}


def tz_ring(data, head):
    """({"format", "wrap", "offset", "length", "text"}, [lines oldest first]) of the ring
    buffer. Its position (wrap count and write offset) is just before it: two 32-bit words
    (tzdbg_log_pos_v2_t, enlarged buffers) or two 16-bit ones (tzdbg_log_pos_t)."""
    start = head["ring_off"]
    buf = data[start:start + head["ring_len"]]
    wrap, offset = struct.unpack_from("<2I", data, start - 8)
    position = "32-bit"
    if offset >= head["ring_len"]:
        wrap, offset = struct.unpack_from("<2H", data, start - 4)
        position = "16-bit"
    ring = {"format": position, "wrap": wrap, "offset": offset, "length": head["ring_len"],
            "truncated": len(buf) < head["ring_len"]}
    used = [b for b in buf if b]
    printable = sum(32 <= b < 127 or b in (9, 10, 13) for b in used)
    ring["text"] = bool(used) and printable >= TZ_TEXT * len(used)
    if offset < len(buf):
        buf = buf[offset:] + buf[:offset] if wrap else buf[:offset]
    lines = [line.strip() for line in buf.replace(b"\0", b"").decode("utf-8", "replace")
             .splitlines()]
    if wrap and lines:
        lines = lines[1:]       # the oldest line lost its start to the newer ones
    return ring, [line for line in lines if line]


def decode_tzlog(data):
    """A TZ log area as {"state", ...}: state is zeros, unreadable (no tzdbg_t header fits:
    encrypted or another layout), encrypted (the header counters read, the ring buffer is not
    text), empty (no ring buffer bytes) or plain."""
    if not any(data):
        return {"state": "zeros"}
    head = tz_header(data)
    if head is None:
        return {"state": "unreadable",
                "first_words": [f"0x{w:08x}" for w in struct.unpack_from("<8I", data)]}
    boot_layout, boot = tz_boot_table(data, head)
    resets = [struct.unpack_from("<2I", data, head["reset_info_off"] + 8 * n)
              for n in range(head["cpu_count"])]
    int_layout, interrupts = tz_interrupts(data, head)
    ring, lines = tz_ring(data, head)
    state = "plain" if ring["text"] else "encrypted" if any(
        data[head["ring_off"]:head["ring_off"] + head["ring_len"]]) else "empty"
    return {"state": state, "header": head, "boot_layout": boot_layout, "boot": boot,
            "resets": [list(r) for r in resets], "int_layout": int_layout,
            "interrupts": interrupts, "ring": ring, "lines": lines if ring["text"] else []}


def tz_state_text(decoded):
    """A TZ log area's state and layout in words."""
    state = decoded["state"]
    if state == "zeros":
        return "all zeros"
    if state == "unreadable":
        return ("unreadable: no tzdbg_t header fits (encrypted or another layout), first words "
                + " ".join(decoded["first_words"]))
    head, ring = decoded["header"], decoded["ring"]
    text = (f"tzdbg_t magic 0x{head['magic_num']:08x}, version 0x{head['version']:08x}, "
            f"{head['cpu_count']} CPUs, boot table {decoded['boot_layout']}, interrupt table "
            f"{decoded['int_layout'] or 'not recognised'}, ring buffer {ring['length']} bytes "
            f"at 0x{head['ring_off']:x} ({ring['format']} position, wrap {ring['wrap']}, "
            f"offset {ring['offset']}"
            + (", longer than the area read" if ring["truncated"] else "") + ")")
    if state == "plain":
        return f"plain: {text}, {len(decoded['lines'])} lines"
    if state == "encrypted":
        return f"ring buffer encrypted (not text), header counters readable: {text}"
    return f"ring buffer empty: {text}"


def tz_reset_text(decoded):
    """Reset type and count per CPU."""
    return ", ".join(f"cpu{n} 0x{kind:x}/{count}" for n, (kind, count)
                     in enumerate(decoded["resets"]))


def tz_counters(decoded):
    """{counter name: [value per CPU]} of the boot table, reset counts and interrupts."""
    out = {name: [cpu[name] for cpu in decoded["boot"]] for name in decoded["boot"][0]}
    out["reset_type"] = [kind for kind, _ in decoded["resets"]]
    out["reset_cnt"] = [count for _, count in decoded["resets"]]
    out.update({f"interrupt {name}": counts for name, counts in decoded["interrupts"].items()})
    return out


def tz_changes(start, now):
    """Lines of the counters that changed from the start reading to now, per CPU."""
    before, after = tz_counters(start), tz_counters(now)
    lines = []
    for name, values in after.items():
        old = before.get(name, [])
        changed = [f"cpu{n} {old[n] if n < len(old) else '?'} -> {value}"
                   for n, value in enumerate(values) if n >= len(old) or old[n] != value]
        if changed:
            lines.append(f"{name}: " + ", ".join(changed))
    return lines


def tz_progress(decoded):
    """(the boot table counters summed, the ring buffer's bytes written), which only grow
    while the area is kept."""
    ring = decoded["ring"]
    return (sum(sum(cpu.values()) for cpu in decoded["boot"]),
            ring["wrap"] * ring["length"] + ring["offset"])


def tz_survived(before, now):
    """Whether the area kept the reading before a reset, from its counters and ring position."""
    (counters, written), (counters2, written2) = tz_progress(before), tz_progress(now)
    kept = counters2 >= counters and written2 >= written
    return (("yes" if kept else "no") + f": boot table counters {counters} -> {counters2}, "
            f"ring buffer bytes written {written} -> {written2}")


# Floor and cap

def usb_line_time(line):
    """The UTC time of a dwc2 line of the Pi's kernel log (journalctl -o short-iso-precise),
    or None for any other line."""
    if "dwc2" not in line:
        return None
    try:
        when = datetime.datetime.fromisoformat(line.split()[0])
    except (ValueError, IndexError):
        return None
    if when.tzinfo is None:
        return None
    return when.astimezone(datetime.timezone.utc).replace(tzinfo=None)


def cmdline_args(text):
    """The words of --cmdline, refusing characters a GRUB drop-in line cannot hold."""
    for bad in '"$`\\\'\n':
        if bad in text:
            raise argparse.ArgumentTypeError(f"--cmdline cannot hold {bad!r}")
    words = text.split()
    if not words:
        raise argparse.ArgumentTypeError("--cmdline is empty")
    return " ".join(words)


def grub_dropin(args):
    """The text of the GRUB drop-in that adds args to the default entries' command line."""
    return ("# load-test.py --cmdline: added for one test and removed when it ends\n"
            f'GRUB_CMDLINE_LINUX_DEFAULT="${{GRUB_CMDLINE_LINUX_DEFAULT}} {args}"\n')


def cmdline_has(cmdline, args):
    """Whether every word of args is a word of the kernel command line."""
    words = (cmdline or "").split()
    return all(word in words for word in args.split())


def module_params(args):
    """[(module.parameter, value)] of the words of args that set a module or core parameter
    (module.parameter=value, or module.parameter alone for a bool set to Y)."""
    out = []
    for word in args.split():
        name, equals, value = word.partition("=")
        module, dot, param = name.partition(".")
        if dot and module and param:
            out.append((f"{module.replace('-', '_')}.{param.replace('-', '_')}",
                        value if equals else "Y"))
    return out


BOOL_WORDS = {"y": "Y", "yes": "Y", "1": "Y", "on": "Y", "true": "Y",
              "n": "N", "no": "N", "0": "N", "off": "N", "false": "N"}


def param_reads(asked, reads):
    """Whether a parameter that reads `reads` in /sys/module took the value asked."""
    if reads is None:
        return False
    if reads in ("Y", "N"):
        return BOOL_WORDS.get(asked.lower()) == reads
    return reads == asked


def late_names(args):
    """The remoteprocs a --cmdline leaves for the run to start (qcom_q6v5_pas.late_boot)."""
    wanted = ".".join(LATE_PARAM)
    return [name for param, value in module_params(args or "") if param == wanted
            for name in value.split(",") if name]


def cpu_list(text):
    """An --idle-cpus argument: the CPU numbers of a kernel CPU list such as 0-5,12, in
    order."""
    cpus = set()
    for part in text.split(","):
        low, dash, high = part.partition("-")
        try:
            low, high = int(low), int(high if dash else low)
        except ValueError:
            low, high = 0, -1
        if low < 0 or low > high:
            raise argparse.ArgumentTypeError(f"{text!r} is not a CPU list such as 0-5,12")
        cpus.update(range(low, high + 1))
    return sorted(cpus)


def cpu_ranges(numbers):
    """The kernel CPU list of CPU numbers: [0, 1, 2, 12] gives 0-2,12."""
    ranges = []
    for n in sorted(numbers):
        if ranges and ranges[-1][1] == n - 1:
            ranges[-1][1] = n
        else:
            ranges.append([n, n])
    return ",".join(f"{a}" if a == b else f"{a}-{b}" for a, b in ranges)


def latency_us(text):
    """A --latency argument: microseconds, 0 or more."""
    try:
        us = int(text)
    except ValueError:
        us = -1
    if us < 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not a latency in microseconds")
    return us


def freq_spec(text):
    """A --freq, --floor or --cap argument: "min", "max" or a frequency in kHz."""
    if text in ("min", "max"):
        return text
    try:
        khz = int(text)
    except ValueError:
        khz = 0
    if khz <= 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not min, max or a frequency in kHz")
    return khz


def floor_list(text):
    """The sweep's --floor argument: frequency specs separated by commas."""
    return [freq_spec(item.strip()) for item in text.split(",")]


def fixed_freq(spec, policy):
    """The kHz a --freq, --floor or --cap spec sets for a policy, from its read-out
    {"min", "max", "available", ...}: cpuinfo_min_freq for min, cpuinfo_max_freq for max, else
    the highest available frequency not above spec."""
    if spec in ("min", "max"):
        return policy[spec]
    below = [khz for khz in policy["available"] if khz <= spec]
    if not below:
        raise ValueError(f"no available frequency at or below {spec} kHz "
                         f"(lowest {min(policy['available'], default='none')})")
    return max(below)


def freq_departures(floor, cap, sample):
    """{policy: MHz} of the policies in a sample more than 1 % below their floor or above their
    cap (both {policy: kHz}, either empty)."""
    out = {}
    for policy, mhz in (sample.get("freq") or {}).items():
        if mhz is None:
            continue
        khz = mhz * 1000
        if (policy in floor and khz < floor[policy] * (1 - FREQ_SLACK)
                or policy in cap and khz > cap[policy] * (1 + FREQ_SLACK)):
            out[policy] = mhz
    return out


def limits_text(floor, cap, policy):
    """"floor X MHz, cap Y MHz" for a policy, or "fixed X MHz" when they are the same."""
    low, high = floor.get(policy), cap.get(policy)
    if low is not None and low == high:
        return f"fixed {low / 1000:.1f} MHz"
    return ", ".join(f"{name} {khz / 1000:.1f} MHz" for name, khz in (("floor", low), ("cap", high))
                     if khz is not None)


# Idle states

def state_number(state):
    return int(state[5:])


def cpu_number(cpu):
    return int(cpu[3:])


def wfi_states(cpus, only=None):
    """The --idle wfi settings for a cpuidle reading {cpu: {state: {...}}}: every state but
    state 0 (WFI) disabled, as {cpu: {state: 1}}, on every CPU or the CPU numbers in only."""
    return {cpu: {state: 1 for state in states if state != "state0"}
            for cpu, states in cpus.items() if only is None or cpu_number(cpu) in only}


def idle_names(cpus):
    """{state: name} of every state any CPU has, in state order."""
    names = {}
    for states in cpus.values():
        for state, info in states.items():
            names.setdefault(state, info["name"])
    return dict(sorted(names.items(), key=lambda item: state_number(item[0])))


def usage_totals(cpus, only=None):
    """{state: entries} of each state, summed over the CPUs (or the CPU numbers in only)."""
    totals = {}
    for cpu, states in cpus.items():
        if only is not None and cpu_number(cpu) not in only:
            continue
        for state, info in states.items():
            totals[state] = totals.get(state, 0) + info["usage"]
    return dict(sorted(totals.items(), key=lambda item: state_number(item[0])))


def group_usage(reading):
    """{policy: {state: entries}} of a cpuidle reading, summed over each policy's CPUs."""
    return {policy: usage_totals(reading["cpus"], cpus)
            for policy, cpus in reading.get("groups", {}).items()}


def idle_usage(readings):
    """({state: entries} between readings ({"boot", "usage"}, in order) on the same boot, summed,
    or None with no two readings on one boot; True if a reset left a stretch uncounted)."""
    counted, gap = None, False
    for earlier, later in zip(readings, readings[1:]):
        if earlier["boot"] != later["boot"]:
            gap = True
            continue
        counted = counted or {}
        for state, entries in later["usage"].items():
            counted[state] = counted.get(state, 0) + entries - earlier["usage"].get(state, 0)
    return counted, gap


# Samples, devices and events

def parse_sample(line):
    """A sampler line as a dict, or None if it is not one."""
    try:
        sample = json.loads(line)
    except ValueError:
        return None
    if not isinstance(sample, dict) or not sample.get("boot"):
        return None
    return sample


def sample_row(sample, when, phase):
    bat, temp = sample.get("bat") or {}, sample.get("temp") or {}
    row = {"time": when, "phase": phase, "boot_id": sample["boot"],
           "uptime_s": sample.get("uptime"), "load1": sample.get("load"),
           "temp_cpu_c": temp.get("cpu"), "temp_gpu_c": temp.get("gpu"),
           "temp_other_c": temp.get("other"), "bat_voltage_v": bat.get("voltage"),
           "bat_current_a": bat.get("current"), "bat_power_w": bat.get("power"),
           "bat_capacity": bat.get("capacity"), "ac_online": sample.get("ac")}
    for policy, mhz in (sample.get("freq") or {}).items():
        row[f"freq_{policy}_mhz"] = mhz
    return {key: "" if value is None else value for key, value in row.items()}


def gpu_device(listing):
    """(name, UUID) of the first Vulkan device in `vkmark -L` output that is not a CPU renderer."""
    devices, current = [], {}
    for line in listing.splitlines():
        if "Physical Device" in line:
            current = {}
            devices.append(current)
        elif ":" in line:
            key, value = line.split(":", 1)
            current[key.strip()] = value.strip()
    for device in devices:
        name = device.get("Device Name", "")
        if name and device.get("Device UUID") and "llvmpipe" not in name.lower():
            return name, device["Device UUID"]
    return None


def read_events(folder):
    events = []
    for line in (Path(folder) / "events.log").read_text().splitlines():
        when, kind, data = (line.split(" ", 2) + ["{}"])[:3]
        events.append(dict(json.loads(data), time=when, kind=kind))
    return events


def read_kernel(folder, name="kernel.log", marker=" === dmesg boot_id="):
    """Kernel log lines per boot ID, in order."""
    boots, boot = collections.defaultdict(list), None
    path = Path(folder) / name
    for line in path.read_text(errors="replace").splitlines() if path.exists() else []:
        if marker in line:
            boot = line.split("boot_id=", 1)[1].split()[0]
        else:
            boots[boot].append(line)
    return boots


def read_netconsole(folder):
    """netconsole.log lines per boot ID, in order: the lines after each boot's marker."""
    return read_kernel(folder, "netconsole.log", " === netconsole boot_id=")


def crashed(line):
    """The remoteproc named in a kernel log line that reports its crash, or None."""
    if CRASH not in line:
        return None
    return line.split(CRASH, 1)[1].split(":", 1)[0].strip() or None


class NetconsoleLog:
    """Datagrams from the laptop's netconsole written as lines, each with the Pi's receive
    time. netconsole splits long messages across datagrams, so a datagram that does not end
    in a newline leaves a partial line for the next one to complete; flush() writes it alone
    when nothing more comes."""

    def __init__(self, file):
        self.file, self.partial, self.when = file, "", None

    def feed(self, data, when):
        """Write the lines a datagram completes; returns them."""
        text = data.decode("utf-8", errors="replace")
        if not text:
            return []
        if not self.partial:
            self.when = when
        *lines, self.partial = (self.partial + text).split("\n")
        for line in lines:
            self.file.write(f"{self.when} {line.rstrip(chr(13))}\n")
            self.when = when
        self.file.flush()
        return [line.rstrip() for line in lines]

    def flush(self):
        if self.partial:
            self.file.write(f"{self.when} {self.partial.rstrip(chr(13))}\n")
            self.partial = ""
            self.file.flush()


# On the Pi: the run

def stdin_script(length):
    """Python source for python3 -c that runs the first length bytes of standard input as
    the script and leaves the rest of standard input to it. No double quote in it."""
    return f"import sys; exec(compile(sys.stdin.buffer.read({length}), 'load-test.py', 'exec'))"


def ssh_argv(user, command):
    return ["ssh", "-i", str(PI_KEY), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR", "-o", "ServerAliveInterval=2", "-o", "ServerAliveCountMax=3",
            f"{user}@{LAPTOP}", command]


class Failure(Exception):
    pass


class Run:
    def __init__(self, folder, user):
        self.dir, self.user = Path(folder), user
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.phase, self.boot, self.last_time = "start", None, None
        self.uptime = None          # the laptop's uptime in the last sample, in seconds
        self.rebooting = False      # the next new boot ID is a reboot the run asked for
        self.last_sample = time.monotonic()
        self.streams = []
        self.writer = None
        self.floor_spec = self.cap_spec = None      # --floor and --cap: max, kHz or None
        self.policies, self.freq_before = {}, {}        # the cpufreq reading before the run
        self.floor, self.cap = {}, {}                   # {policy: kHz} in force
        self.off = {}       # policy: [departure number, monotonic, lowest MHz] while off limits
        self.idle_spec = None       # --idle: wfi or None
        self.idle_cpus = None       # --idle-cpus: [CPU numbers] or None for every CPU
        self.idle_before = {}       # {cpu: {state: disable}} before the run
        self.idle_wanted = {}       # {cpu: {state: disable}} the run writes
        self.latency_us = None      # --latency: microseconds or None
        self.holder = None          # the SSH process holding the latency limit
        self.departures = 0
        self.domain_last = None     # (UTC, monotonic, reading) from the domain stream
        self.domains_read = 0.0     # monotonic time of the last domain-usage event
        self.receiver = None        # the UDP socket netconsole sends to, while it runs
        self.pi_ip = None           # the Pi's address on the bench's USB network
        self.level_before = None    # the console log level before the run
        self.crashes = set()        # (boot, kernel log line) of the crashes handled
        self.copied = set()         # (boot, devcdN) copied
        self.dump_lock = threading.Lock()
        self.tz_on = False          # the TZ log reads work: read again after each reset
        self.tz_classify = False    # --tzlog classify: stop before the TZ log area is read
        self.tz_copy = None         # --tzlog copy: the address of the buffer TZ copies to
        self.cmdline = None         # --cmdline: the words added to the kernel command line
        self.dropin = False         # the --cmdline GRUB drop-in is on the laptop
        self.late = []              # remoteprocs the run starts on each boot (late_boot)
        self.dtb = None             # --dtb: a blob on the laptop to boot for the run
        self.dtb_set = False        # the blob is installed and the original kept
        self.expected = None        # (tree hash, watched parameters) of the run's first boot
        self.usb = None             # the Pi's kernel log follower
        self.samples = open(self.dir / "samples.csv", "a", newline="")
        self.kernel = open(self.dir / "kernel.log", "a", errors="replace")
        self.netlog = NetconsoleLog(open(self.dir / "netconsole.log", "a", errors="replace"))

    def close(self):
        self.samples.close()
        self.kernel.close()
        self.netlog.flush()
        self.netlog.file.close()

    # Connections to the laptop

    def laptop(self, command, timeout=60, check=True):
        try:
            result = subprocess.run(ssh_argv(self.user, command), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Failure(f"{command.split()[0]} on the laptop: no answer in {timeout} s")
        if check and result.returncode != 0:
            raise Failure(f"{command} on the laptop failed: {result.stdout.strip()}")
        return result.stdout

    def boot_id(self):
        try:
            boot = self.laptop("cat /proc/sys/kernel/random/boot_id", timeout=20).strip()
        except Failure:
            return None
        return boot or None

    def pmic(self):
        return pmic_reading(self.user)

    def kernel_release(self):
        try:
            return self.laptop("uname -r", timeout=20).strip()
        except Failure as error:
            return f"not read: {error}"

    def root_script(self, what, command, *args):
        """The JSON reading this file prints on the laptop (as root) after `command args`."""
        with open(__file__, "rb") as script:
            try:
                result = subprocess.run(ssh_argv(self.user, f"sudo python3 -I - {command} "
                                                 + " ".join(args)), stdin=script,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, timeout=60)
            except subprocess.TimeoutExpired:
                raise Failure(f"{what} on the laptop: no answer in 60 s")
        for line in result.stdout.splitlines():
            try:
                reading = json.loads(line)
            except ValueError:
                continue
            if isinstance(reading, dict):
                return reading
        raise Failure(f"{what} on the laptop failed: {result.stdout.strip()}")

    def freq_script(self, *args):
        """The cpufreq reading after `_freq args` on the laptop."""
        return self.root_script("cpufreq", "_freq", *args)

    def idle_script(self, *args):
        """The cpuidle reading after `_idle args` on the laptop."""
        return self.root_script("cpuidle", "_idle", *args)

    def set_freq(self, limits):
        """Write {policy: (min, max)} kHz; True if the laptop reads them back."""
        args = ",".join(f"{p}={low}:{high}" for p, (low, high) in limits.items())
        reading = self.freq_script("set", args)
        now = {p: [r["min_now"], r["max_now"]] for p, r in reading.items() if p in limits}
        return all(now.get(p) == list(v) for p, v in limits.items()), now

    def fix_freq(self, why):
        """Write the floor and cap to every policy; the first call reads what they were.

        A policy without a floor keeps its scaling_min_freq from before the run, one without a
        cap its scaling_max_freq. A failure is an error at the start or a sweep step, and an
        event after a reset."""
        if self.floor_spec is None and self.cap_spec is None:
            return
        try:
            if not self.policies:
                self.policies = self.freq_script("read")
                self.freq_before = {p: [r["min_now"], r["max_now"]]
                                    for p, r in self.policies.items()}
            floor, cap = {}, {}
            for option, spec, chosen in (("--floor", self.floor_spec, floor),
                                         ("--cap", self.cap_spec, cap)):
                if spec is not None:
                    try:
                        chosen.update({p: fixed_freq(spec, r) for p, r in self.policies.items()})
                    except ValueError as error:
                        raise Failure(f"{option} {spec}: {error}")
            limits = {p: (floor.get(p, low), cap.get(p, high))
                      for p, (low, high) in self.freq_before.items()}
            bad = {p: v for p, v in limits.items() if v[0] > v[1]}
            if bad:
                raise Failure(f"floor above cap: {bad}")
            ok, now = self.set_freq(limits)
        except Failure as error:
            self.event("freq-set", phase=self.phase, why=why, error=str(error))
            if why not in ("reset", "reboot"):
                raise
            return
        with self.lock:
            self.floor, self.cap, self.off = floor, cap, {}
        self.event("freq-set", phase=self.phase, why=why, floor=self.floor_spec or "",
                   cap=self.cap_spec or "", floor_khz=floor, cap_khz=cap,
                   before_khz=self.freq_before, now_khz=now, ok=ok)
        if not ok and why not in ("reset", "reboot"):
            raise Failure(f"cpufreq limits not taken: asked {limits}, reads {now}")

    def restore_freq(self):
        if not self.freq_before:
            return
        try:
            ok, now = self.set_freq(self.freq_before)
        except Failure as error:
            self.event("freq-restored", error=str(error))
            return
        self.event("freq-restored", restored_khz=self.freq_before, now_khz=now, ok=ok)

    def set_idle(self, settings):
        """Write {cpu: {state: disable}}; (True if the laptop reads them back, the reading)."""
        args = ",".join(f"{cpu}/{state}={value}" for cpu, states in settings.items()
                        for state, value in states.items())
        reading = self.idle_script("set", args)
        ok = all(reading["cpus"].get(cpu, {}).get(state, {}).get("disable") == value
                 for cpu, states in settings.items() for state, value in states.items())
        return ok, reading

    def fix_idle(self, why):
        """Write the --idle states to every CPU; the first call reads what they were. A
        failure is an error at the start and an event after a reset."""
        if self.idle_spec is None:
            return
        try:
            if not self.idle_before:
                reading = self.idle_script("read")
                if self.idle_cpus is not None:
                    missing = [n for n in self.idle_cpus if f"cpu{n}" not in reading["cpus"]]
                    if missing:
                        raise Failure(f"--idle-cpus: CPUs {cpu_ranges(missing)} have no "
                                      "cpuidle states")
                wanted = wfi_states(reading["cpus"], self.idle_cpus)
                if not any(wanted.values()):
                    raise Failure("the laptop has no cpuidle state besides state 0")
                self.idle_before = {cpu: {state: info["disable"] for state, info in states.items()}
                                    for cpu, states in reading["cpus"].items()}
                self.idle_wanted = wanted
            ok, reading = self.set_idle(self.idle_wanted)
        except Failure as error:
            self.event("idle-set", phase=self.phase, why=why, error=str(error))
            if why not in ("reset", "reboot"):
                raise
            return
        names = idle_names(reading["cpus"])
        self.event("idle-set", phase=self.phase, why=why, idle=self.idle_spec, names=names,
                   disabled=sorted({s for states in self.idle_wanted.values() for s in states},
                                   key=state_number),
                   cpus=len(self.idle_wanted),
                   limited=sorted(map(cpu_number, self.idle_wanted)),
                   only=cpu_ranges(self.idle_cpus) if self.idle_cpus is not None else "",
                   groups=reading.get("groups", {}), before=self.idle_before,
                   now={cpu: {state: info["disable"] for state, info in states.items()}
                        for cpu, states in reading["cpus"].items()},
                   ok=ok, boot=reading["boot"], usage=usage_totals(reading["cpus"]),
                   group_usage=group_usage(reading))
        if not ok and why not in ("reset", "reboot"):
            raise Failure("cpuidle states not taken: see the idle-set event in events.log")

    def read_idle_usage(self):
        """Record the cpuidle usage counts (with --idle), at the start and end of a phase."""
        if self.idle_spec is None:
            return
        try:
            reading = self.idle_script("read")
        except Failure as error:
            self.event("idle-usage", phase=self.phase, error=str(error))
            return
        self.event("idle-usage", phase=self.phase, boot=reading["boot"],
                   usage=usage_totals(reading["cpus"]), group_usage=group_usage(reading))

    def restore_idle(self):
        if not self.idle_before:
            return
        settings = {cpu: {state: self.idle_before[cpu][state] for state in states}
                    for cpu, states in self.idle_wanted.items()}
        try:
            ok, _ = self.set_idle(settings)
        except Failure as error:
            self.event("idle-restored", error=str(error))
            return
        self.event("idle-restored", restored=settings, ok=ok)

    def latency_holder(self, us):
        """(the process holding the limit on the laptop, its first reading)."""
        holder = self.remote(f"sudo python3 -I - _latency {us}")
        first = []
        got = threading.Event()

        def drain():
            for line in holder.stdout:
                if not first:
                    try:
                        reading = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(reading, dict):
                        first.append(reading)
                        got.set()
            got.set()
        threading.Thread(target=drain, daemon=True).start()
        got.wait(60)
        if not first:
            holder.kill()
            raise Failure("the latency holder on the laptop printed no reading")
        return holder, first[0]

    def hold_latency(self, why):
        """Hold the --latency limit on the laptop (again after a reset). A failure is an
        error at the start and an event after a reset."""
        if self.latency_us is None:
            return
        self.release_latency(quiet=True)
        try:
            self.holder, reading = self.latency_holder(self.latency_us)
        except Failure as error:
            self.event("latency-set", phase=self.phase, why=why, error=str(error))
            if why not in ("reset", "reboot"):
                raise
            return
        ok = reading.get("now_us") == self.latency_us
        self.event("latency-set", phase=self.phase, why=why, requested_us=self.latency_us,
                   now_us=reading.get("now_us"), ok=ok)
        if not ok and why not in ("reset", "reboot"):
            raise Failure(f"CPU latency limit not taken: asked {self.latency_us} us, reads "
                          f"{reading.get('now_us')} us")

    def release_latency(self, quiet=False):
        """End the holder: the limit goes when its SSH connection does."""
        if self.holder is None:
            return
        self.holder.kill()
        try:
            self.holder.wait(10)
        except subprocess.TimeoutExpired:
            pass
        self.holder = None
        if not quiet:
            self.event("latency-released")

    # The laptop's USB host, seen from the Pi

    def start_usb_watch(self):
        """Follow the Pi's kernel log and record the start of every laptop boot cycle (the
        first dwc2 line after USB_GAP seconds without one) as a usb-drop event."""
        try:
            self.usb = subprocess.Popen(USB_LOG, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, errors="replace")
        except OSError as error:
            self.event("usb-watch", error=str(error))
            return
        threading.Thread(target=self.follow_usb, args=(self.usb,), daemon=True).start()

    def follow_usb(self, follower):
        last = None
        for line in follower.stdout:
            when = usb_line_time(line)
            if when is None:
                continue
            if last is None or (when - last).total_seconds() > USB_GAP:
                self.event("usb-drop", at=when.strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z",
                           phase=self.phase)
            last = when

    def stop_usb_watch(self):
        if self.usb is not None:
            self.usb.kill()
            self.usb = None

    # Kernel command line

    def write_laptop(self, path, text):
        """Write text to path on the laptop, as root."""
        try:
            result = subprocess.run(ssh_argv(self.user, f"sudo tee {path} >/dev/null"),
                                    input=text, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            raise Failure(f"writing {path} on the laptop: no answer in 30 s")
        if result.returncode != 0:
            raise Failure(f"writing {path} on the laptop failed: {result.stdout.strip()}")

    def wait_new_boot(self, before):
        """The laptop's boot ID once it answers SSH with one other than before."""
        started = time.monotonic()
        while (boot := self.boot_id()) in (None, before):
            if time.monotonic() - started > REBOOT_WAIT:
                raise Failure(f"the laptop did not come back from a reboot within "
                              f"{REBOOT_WAIT} s")
            time.sleep(5)
        return boot

    def set_dtb(self):
        """--dtb: install the blob as the running kernel's /boot/dtb (the original kept as
        .orig once)."""
        out = self.laptop(
            f'R=$(uname -r); [ -e /boot/dtb-$R.orig ] || sudo cp /boot/dtb-$R /boot/dtb-$R.orig'
            f' && sudo cp {self.dtb} /boot/dtb-$R && echo $R && sha256sum /boot/dtb-$R'
            f' | cut -d" " -f1', timeout=60).split()
        self.dtb_set = out[0] if out else True
        self.event("dtb-set", dtb=self.dtb, release=out[0] if out else "",
                   sha256=out[-1] if out else "")

    def restore_dtb(self):
        """Put the original /boot/dtb back; the next boot uses it."""
        if not self.dtb_set:
            return
        try:
            release = self.dtb_set if isinstance(self.dtb_set, str) else "$(uname -r)"
            self.laptop(f'R={release}; sudo cp /boot/dtb-$R.orig /boot/dtb-$R', timeout=60)
        except Failure as error:
            self.event("dtb-restored", error=str(error))
            return
        self.dtb_set = False
        self.event("dtb-restored")

    def prepare_boot(self, boot):
        """--dtb and --cmdline: install them and reboot once, whatever the uptime; the new boot
        ID."""
        if self.dtb:
            self.set_dtb()
        if self.cmdline:
            self.write_laptop(GRUB_DROPIN, grub_dropin(self.cmdline))
            self.dropin = True
            self.laptop("sudo update-grub", timeout=600)
            self.event("cmdline-set", args=self.cmdline, dropin=GRUB_DROPIN, boot_before=boot)
        return self.setup_reboot(boot)

    def setup_reboot(self, boot):
        self.event("reboot-asked", phase="start", boot_before=boot, why="setup")
        try:
            self.laptop("sudo systemctl reboot", timeout=30, check=False)
        except Failure:
            pass
        boot = self.wait_new_boot(boot)
        self.event("kernel", phase=self.phase, release=self.kernel_release(), boot_id=boot)
        return boot

    def remove_cmdline(self):
        """Remove the --cmdline drop-in and update GRUB; the next boot has no ARGS."""
        if not self.dropin:
            return
        try:
            self.laptop(f"sudo rm -f {GRUB_DROPIN} && sudo update-grub", timeout=600)
        except Failure as error:
            self.event("cmdline-removed", error=str(error))
            return
        self.dropin = False
        self.event("cmdline-removed", dropin=GRUB_DROPIN)

    def params_script(self, *names):
        return self.root_script("parameters", "_params", *names)

    def check_cmdline(self, why):
        """Record the boot's kernel command line and, with --cmdline, whether it holds ARGS and
        each module parameter reads back. A failure is an error after the --cmdline reboot."""
        asked = module_params(self.cmdline or "")
        try:
            reading = self.params_script(*[name for name, _ in asked])
        except Failure as error:
            self.event("cmdline", phase=self.phase, why=why, error=str(error))
            if why == "cmdline":
                raise
            return
        data = {"boot": reading["boot"], "cmdline": reading["cmdline"],
                "release": reading.get("release"), "tree": reading.get("tree"),
                "dtb_file": reading.get("dtb_file"),
                "watched": {n: reading["params"].get(n) for n in WATCH_PARAMS}}
        now = (data["tree"], data["watched"])
        if self.expected is None or why in ("cmdline", "start"):
            self.expected = now
        else:
            differs = [f"device tree {data['tree']} (expected {self.expected[0]})"
                       for _ in [0] if data["tree"] != self.expected[0]]
            differs += [f"{n} reads {data['watched'].get(n)} (expected {v})"
                        for n, v in self.expected[1].items() if data["watched"].get(n) != v]
            data["same"] = not differs
            if differs:
                data["differs"] = differs
        if self.cmdline:
            no_entry = set(reading.get("no_entry", []))
            params = {name: {"asked": value, "reads": reading["params"].get(name),
                             **({"cmdline_only": True} if name in no_entry else {})}
                      for name, value in asked}
            ok = cmdline_has(reading["cmdline"], self.cmdline) and all(
                p.get("cmdline_only") or param_reads(p["asked"], p["reads"])
                for p in params.values())
            data.update(args=self.cmdline, params=params, ok=ok)
        self.event("cmdline", phase=self.phase, why=why, **data)
        if self.cmdline and not data["ok"] and why == "cmdline":
            raise Failure(f"--cmdline not taken: /proc/cmdline is {reading['cmdline']!r}, "
                          f"parameters read {reading['params']}")

    def late_script(self):
        """The late start on the laptop: (exit status, the reading or None, other output)."""
        with open(__file__, "rb") as script:
            try:
                result = subprocess.run(
                    ssh_argv(self.user, f"sudo python3 -I - _late {','.join(self.late)} "
                                        f"{LATE_BY}"),
                    stdin=script, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, timeout=LATE_WAIT)
            except subprocess.TimeoutExpired:
                return None, None, f"no answer in {LATE_WAIT} s"
        for line in result.stdout.splitlines():
            try:
                reading = json.loads(line)
            except ValueError:
                continue
            if isinstance(reading, dict):
                return result.returncode, reading, ""
        return result.returncode, None, result.stdout.strip()[-500:]

    def start_late(self, why, phase):
        """Start the late_boot remoteprocs of this boot (see laptop_late) and record it."""
        if not self.late:
            return
        status, reading, other = self.late_script()
        if reading is None:
            self.event("late-start", phase=phase, why=why, error=other or f"status {status}")
            return
        self.event("late-start", phase=phase, why=why, **reading)

    def late_start(self, why):
        """start_late in the background, so the streams watch the boot meanwhile."""
        if self.late:
            threading.Thread(target=self.start_late, args=(why, self.phase),
                             daemon=True).start()

    def genpd_script(self):
        """The power domain idle state reading on the laptop."""
        return self.root_script("pm_genpd", "_genpd")

    def read_domains(self, at=None):
        """Record the system and cluster domains' idle state counts; at marks a reading
        (phase-end: the end of a phase's load, before its idle)."""
        try:
            reading = self.genpd_script()
        except Failure as error:
            self.event("domain-usage", phase=self.phase, error=str(error))
            return
        self.domains_read = time.monotonic()
        self.event("domain-usage", phase=self.phase, boot=reading["boot"],
                   domains=reading["domains"], **({"at": at} if at else {}),
                   **({"vetoes": reading["vetoes"]} if "vetoes" in reading else {}),
                   **({"stats": reading["stats"]} if "stats" in reading else {}))

    def last_domains(self, phase, boot):
        """Record the domain stream's last reading of boot, taken before the streams stopped,
        if it is newer than the last one recorded: a phase cut short by a reset keeps its
        entries up to that reading."""
        last = self.domain_last
        if last is None or last[1] <= self.domains_read or last[2].get("boot") != boot:
            return
        self.domains_read = last[1]
        self.event("domain-usage", phase=phase, boot=boot, domains=last[2]["domains"],
                   at="last-reading", read_at=last[0],
                   **({"vetoes": last[2]["vetoes"]} if "vetoes" in last[2] else {}),
                   **({"stats": last[2]["stats"]} if "stats" in last[2] else {}))

    def read_domain_stream(self, stream):
        for line in stream.stdout:
            try:
                reading = json.loads(line)
            except ValueError:
                continue
            if isinstance(reading, dict) and "domains" in reading:
                self.domain_last = (utc(), time.monotonic(), reading)

    # Reset capture

    def start_receiver(self):
        """Listen for the laptop's netconsole on the Pi's address on the bench network."""
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect((LAPTOP, NETCONSOLE_PORT))
            self.pi_ip = probe.getsockname()[0]
        finally:
            probe.close()
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            receiver.bind((self.pi_ip, NETCONSOLE_PORT))
        except OSError as error:
            receiver.close()
            raise Failure(f"netconsole: UDP {self.pi_ip}:{NETCONSOLE_PORT} on the Pi: {error}")
        receiver.settimeout(1.0)
        self.receiver = receiver
        threading.Thread(target=self.receive, args=(receiver,), daemon=True).start()

    def receive(self, receiver):
        while self.receiver is receiver:
            try:
                data = receiver.recv(65535)
            except socket.timeout:
                with self.lock:
                    self.netlog.flush()
                continue
            except OSError:
                return
            with self.lock:
                lines = self.netlog.feed(data, utc())
            for line in lines:
                self.kernel_line(line)

    def stop_receiver(self):
        receiver, self.receiver = self.receiver, None
        if receiver is not None:
            time.sleep(1.5)
            receiver.close()

    def netconsole_script(self, *args):
        return self.root_script("netconsole", "_netconsole", *args)

    def netconsole_on(self, why, boot):
        """Point the laptop's netconsole at the Pi (again after a reset) at console log level
        8. A failure is an error at the start and an event after a reset."""
        if self.receiver is None:
            return
        with self.lock:
            self.netlog.flush()
            self.netlog.file.write(f"{utc()} === netconsole boot_id={boot}\n")
            self.netlog.file.flush()
        try:
            reading = self.netconsole_script("on", self.pi_ip, str(NETCONSOLE_PORT),
                                             str(CONSOLE_LEVEL))
        except Failure as error:
            reading = {"error": str(error)}
        if self.level_before is None and "level_before" in reading:
            self.level_before = reading["level_before"]
        ok = ("error" not in reading and reading.get("enabled") is True
              and reading.get("level") == CONSOLE_LEVEL)
        self.event("netconsole-set", phase=self.phase, why=why, ok=ok, **reading)
        if not ok and why not in ("reset", "reboot"):
            raise Failure(f"netconsole not set: {reading.get('error', reading)}")

    def netconsole_off(self):
        if self.level_before is None:
            return
        try:
            reading = self.netconsole_script("off", str(self.level_before))
        except Failure as error:
            reading = {"error": str(error)}
        self.event("netconsole-off", ok="error" not in reading, **reading)

    def kernel_line(self, line):
        """Copy the devcoredumps when a kernel log line (from dmesg or netconsole) reports a
        remoteproc crash, once per crash line and boot."""
        name, boot = crashed(line), self.boot
        if name is None or (boot, line) in self.crashes:
            return
        self.crashes.add((boot, line))
        threading.Thread(target=self.copy_dumps, args=(name, line, boot, self.phase),
                         daemon=True).start()

    def devcd_names(self):
        """The devcoredumps on the laptop: [devcdN]."""
        listing = self.laptop(f"ls {DEVCD}", timeout=10, check=False)
        return sorted(n for n in listing.split() if n.startswith("devcd"))

    def copy_devcd(self, name, path):
        """Copy one devcoredump's data to path: its size in bytes."""
        with open(path, "wb") as out:
            try:
                subprocess.run(ssh_argv(self.user, f"sudo cat {DEVCD}/{name}/data"), stdout=out,
                               stderr=subprocess.DEVNULL, timeout=120)
            except subprocess.TimeoutExpired:
                raise Failure(f"{name}: no end of data in 120 s")
        return path.stat().st_size

    def copy_dumps(self, name, line, boot, phase):
        """Copy every devcoredump not yet copied to dumps/ in the run directory, looking for
        them DUMP_TRIES times after the crash (best effort: the board may reset first)."""
        self.event("crash", phase=phase, remoteproc=name, line=line, boot=boot)
        saved, errors = {}, []
        with self.dump_lock:
            for _ in range(DUMP_TRIES):
                try:
                    names = self.devcd_names()
                except Failure as error:
                    errors.append(str(error))
                    break
                for devcd in names:
                    if (boot, devcd) in self.copied:
                        continue
                    self.copied.add((boot, devcd))
                    folder = self.dir / "dumps"
                    folder.mkdir(exist_ok=True)
                    path = folder / f"{utc()}-{name}-{devcd}.bin"
                    try:
                        saved[path.name] = self.copy_devcd(devcd, path)
                    except (Failure, OSError) as error:
                        errors.append(str(error))
                if saved:
                    break
                time.sleep(DUMP_GAP)
        self.event("dumps", phase=phase, remoteproc=name, boot=boot, saved=saved,
                   errors=errors)

    def bootstatus(self):
        return self.laptop(f"cat {WATCHDOG}", timeout=20).strip()

    def read_bootstatus(self):
        """Record the watchdog's bootstatus after a reset (nonzero: the watchdog reset)."""
        try:
            text = self.bootstatus()
            self.event("watchdog", phase=self.phase, bootstatus=int(text))
        except (Failure, ValueError) as error:
            self.event("watchdog", phase=self.phase, error=str(error))

    def read_pmic(self):
        """Read the PMIC's PON log into events.log."""
        try:
            reading = self.pmic()
        except Failure as error:
            reading = {"error": str(error)}
        self.event("pmic", phase=self.phase, **reading)

    def tzlog_argv(self, length, *mode):
        """The command that runs the TZ log reader on the laptop in mode (see laptop_tzlog):
        Python takes the reader's source as the first length bytes of standard input, which
        leaves the rest of standard input to the reader for the acknowledgements."""
        return ssh_argv(self.user, " ".join(
            [f'sudo python3 -I -c "{stdin_script(length)}" _tzlog', *mode]))

    def tzlog_script(self, *mode):
        """(exit status or None, the stage lines, the other output) of the TZ log reader on
        the laptop in mode. Every stage line is acknowledged as it arrives, so the reader
        does its next stage only when the Pi has the line of the one before."""
        source = Path(__file__).read_bytes()
        process = subprocess.Popen(self.tzlog_argv(len(source), *mode), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        timer = threading.Timer(TZ_WAIT, process.kill)
        timer.start()
        readings, other = [], []
        try:
            process.stdin.write(source)
            process.stdin.flush()
        except OSError:
            pass            # the reader is gone: its output and exit status say how
        for raw in process.stdout:
            line = raw.decode("utf-8", "replace").strip()
            try:
                reading = json.loads(line)
            except ValueError:
                reading = None
            if isinstance(reading, dict) and "stage" in reading:
                readings.append(reading)
                try:
                    process.stdin.write(b"ack\n")
                    process.stdin.flush()
                except OSError:
                    pass
            elif line:
                other.append(line)
        try:
            process.stdin.close()
        except OSError:
            pass
        status = process.wait()
        process.stdout.close()
        timer.cancel()
        if status == -signal.SIGKILL:
            return None, readings, f"no answer in {TZ_WAIT} s"
        return status, readings, "\n".join(other)

    def wait_answer(self):
        """(the boot ID once the laptop answers SSH, seconds waited), or (None, WAIT_SSH)."""
        started = time.monotonic()
        while (boot := self.boot_id()) is None:
            if time.monotonic() - started > WAIT_SSH:
                return None, WAIT_SSH
            time.sleep(5)
        return boot, round(time.monotonic() - started)

    def tz_file(self, boot):
        name = f"tzlog-{boot}.bin"
        n = 1
        while (self.dir / name).exists():
            n += 1
            name = f"tzlog-{boot}-{n}.bin"
        return name

    def tz_stages_run(self, why, boot, first, *mode):
        """Run the TZ log reader in mode: (the event data so far, its stage lines). The data
        has a result if the stages did not all report: refused (a stage said it failed) or
        faulted (the line of missing_stage did not arrive; first if none did)."""
        status, readings, other = self.tzlog_script(*mode)
        last = readings[-1] if readings else {}
        data = {"phase": self.phase, "why": why, "boot": boot}
        for line in readings:
            if "pointer" in line:
                data["pointer"] = f"0x{line['pointer']:08x}"
            if "where" in line:
                data["area_in"] = {key: line[key] for key in ("where", "name") if key in line}
            if "error" not in line:
                data["last_stage"] = [line["stage"], f"0x{line['address']:08x}"]
        missing = last.get("next") if readings else first
        if "error" in last:
            data.update(result="refused", error=f"{last['stage']} at 0x{last['address']:08x}: "
                                                f"{last['error']}")
        elif missing:
            data.update(result="faulted", status=status, error=(other or "no output")[-500:],
                        missing_stage=[missing[0], f"0x{missing[1]:08x}"])
        return data, readings

    def tz_stages_done(self, kind, data, boot, good):
        """Record a TZ log event of kind once the laptop answers again: a new boot ID makes
        its result a reset. The TZ log work goes on in the run only after a result in good.
        Returns the boot ID now, or None if the laptop does not answer."""
        now, waited = self.wait_answer()
        if now is None:
            data.update(result="no answer", waited_s=waited)
        elif now != boot:
            data.update(result="reset", boot_after=now, ssh_back_after_s=waited)
        self.tz_on = data["result"] in good
        self.event(kind, **data)
        if data["result"] == "reset":
            self.event("kernel", phase=self.phase, release=self.kernel_release(), boot_id=now)
            self.read_pmic()
            self.read_bootstatus()
        return now

    def read_tzlog(self, why, boot, before=None):
        """Read the TZ log in stages into tzlog-<boot>.bin: at the start, and after a reset
        (or reboot, from the boot before) while the reads work; with --tzlog copy, copy_tzlog
        instead. A read that is refused, faults or resets the laptop stops the reads for the
        run, and is put down to the stage whose line did not arrive. Returns the boot ID
        after the read, or None if the laptop does not answer."""
        if why != "start" and not self.tz_on:
            return boot
        if self.tz_copy is not None:
            return self.copy_tzlog(why, boot, before)
        data, readings = self.tz_stages_run(why, boot, ["pointer", TZ_LOG_POINTER],
                                            *(["classify"] if self.tz_classify else []))
        raw = bytes.fromhex("".join(line.get("raw", "") for line in readings))
        if "result" in data:
            pass
        elif len(raw) == TZ_LOG_SIZE:
            name = self.tz_file(boot)
            (self.dir / name).write_bytes(raw)
            data.update(result="read", file=name)
        elif readings[-1].get("pointer") == 0:
            data["result"] = "pointer 0"
        else:
            data["result"] = "classified"
        return self.tz_stages_done("tzlog", data, boot, ("read", "pointer 0", "classified"))

    def copy_tzlog(self, why, boot, before):
        """--tzlog copy: after a reset or reboot, read the buffer TZ copies the log of the
        boot before to (a copy is saved as tzlog-<before>.bin); then, and at the start, fill
        the buffer with the pattern and arm the copy for the next start-up. Returns as
        read_tzlog does; a buffer address refused at the start ends the run."""
        address = f"0x{self.tz_copy:x}"
        data, readings = self.tz_stages_run(why, boot, ["check", self.tz_copy], "copy", address,
                                            "read" if before else "fill")
        data["address"] = address
        if before:
            data["boot_before"] = before
        raw = bytes.fromhex("".join(line.get("raw", "") for line in readings))
        if len(raw) == TZ_LOG_SIZE:
            words = struct.unpack(f"<{TZ_LOG_SIZE // 4}I", raw)
            if words[0] == TZ_MAGIC:
                name = self.tz_file(before)
                (self.dir / name).write_bytes(raw)
                data.update(buffer="copy", file=name)
            elif set(words) == {TZ_COPY_PATTERN}:
                data["buffer"] = "pattern"
            else:
                data.update(buffer="neither", first_words=[f"0x{w:08x}" for w in words[:8]])
        differ = [f"{line['stage']} at 0x{line['address']:08x}"
                  + (f" (wrote 0x{line['wrote']:08x}, reads 0x{line['reads']:08x})"
                     if "wrote" in line else "")
                  for line in readings if line.get("kept") is False]
        if "result" in data:
            pass
        elif differ:
            data.update(result="not kept", differ=differ)
        else:
            data["result"] = "armed"
        now = self.tz_stages_done("tzcopy", data, boot, ("armed",))
        if why == "start" and data["result"] == "refused" and "last_stage" not in data:
            raise Failure(f"--tzlog copy: {data['error']}")
        return now

    def remote(self, command):
        """Popen of this file run on the laptop with command's arguments."""
        with open(__file__, "rb") as script:
            return subprocess.Popen(ssh_argv(self.user, command), stdin=script,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    errors="replace")

    def start_streams(self, boot):
        with self.lock:
            self.kernel.write(f"{utc()} === dmesg boot_id={boot}\n")
            self.kernel.flush()
            self.last_sample = time.monotonic()
        self.boot = boot
        sampler = self.remote("python3 -I - _sample")
        kernel = subprocess.Popen(ssh_argv(self.user, "sudo dmesg -w"), stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, errors="replace")
        domains = self.remote(f"sudo python3 -I - _genpd {DOMAIN_EVERY}")
        self.streams = [sampler, kernel, domains]
        threading.Thread(target=self.read_samples, args=(sampler,), daemon=True).start()
        threading.Thread(target=self.read_kernel_stream, args=(kernel,), daemon=True).start()
        threading.Thread(target=self.read_domain_stream, args=(domains,), daemon=True).start()

    def stop_streams(self, wait=0):
        deadline = time.monotonic() + wait
        for stream in self.streams:
            try:
                stream.wait(max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                stream.kill()
                stream.wait()
        self.streams = []

    def read_samples(self, stream):
        for line in stream.stdout:
            self.take_sample(line)

    def read_kernel_stream(self, stream):
        for line in stream.stdout:
            with self.lock:
                self.kernel.write(f"{utc()} {line.rstrip()}\n")
                self.kernel.flush()
            self.kernel_line(line.rstrip())

    # Records

    def take_sample(self, line):
        sample = parse_sample(line)
        if sample is None:
            return
        with self.lock:
            now = utc()
            row = sample_row(sample, now, self.phase)
            if self.writer is None:
                fields = COLUMNS + sorted((k for k in row if k.startswith("freq_")),
                                          key=lambda k: int(k[11:-4])) + TAIL_COLUMNS
                self.writer = csv.DictWriter(self.samples, fields, extrasaction="ignore")
                if self.samples.tell() == 0:
                    self.writer.writeheader()
            self.writer.writerow(row)
            self.samples.flush()
            self.last_sample, self.last_time, self.boot = time.monotonic(), now, sample["boot"]
            self.uptime = sample.get("uptime")
            changes = self.freq_changes(sample, now)
        for kind, data in changes:
            self.event(kind, **data)

    def freq_changes(self, sample, now):
        """Events for policies that left or came back within their floor and cap (under
        lock)."""
        if not self.floor and not self.cap:
            return []
        changes, off = [], freq_departures(self.floor, self.cap, sample)
        for policy, mhz in off.items():
            if policy not in self.off:
                self.departures += 1
                self.off[policy] = [self.departures, time.monotonic(), mhz]
                changes.append(("freq-left", {"phase": self.phase, "policy": policy,
                                              "n": self.departures, "at": now,
                                              "mhz": mhz,
                                              "limits": limits_text(self.floor, self.cap,
                                                                    policy)}))
            else:
                self.off[policy][2] = min(self.off[policy][2], mhz)
        for policy in [p for p in self.off if p not in off]:
            n, since, lowest = self.off.pop(policy)
            changes.append(("freq-back", {"phase": self.phase, "policy": policy, "n": n,
                                          "lowest_mhz": lowest,
                                          "seconds": round(time.monotonic() - since)}))
        return changes

    def event(self, kind, **data):
        line = f"{utc()} {kind} {json.dumps(data)}"
        with self.lock:
            with open(self.dir / "events.log", "a") as events:
                events.write(line + "\n")
        print(line, flush=True)

    # Watching

    def watch(self, until, tick=1.0):
        """Watch the streams until the monotonic time until: "done", "reset" or "lost"."""
        while time.monotonic() < until:
            time.sleep(tick)
            if time.monotonic() - self.last_sample > STALL:
                result = self.dropped()
                if result != "same":
                    return result
        return "done"

    def wait_uptime(self, seconds, label):
        """Watch until the laptop has been up for seconds, rebooting it first if it has been
        up longer: "done" or "lost". Resets while waiting are recorded as in a phase."""
        self.phase = f"{label} wait"
        if self.uptime is None:
            result = self.watch(time.monotonic() + STALL + 2)
            if result == "lost":
                return result
        if self.uptime is not None and self.uptime > seconds:
            self.event("reboot-asked", phase=self.phase, uptime_s=self.uptime, wanted_s=seconds)
            self.rebooting = True
            try:
                self.laptop("sudo systemctl reboot", timeout=30, check=False)
            except Failure:
                pass
            result = self.watch(time.monotonic() + REBOOT_WAIT)
            if result == "lost":
                return result
            if self.rebooting:
                raise Failure(f"the laptop did not reboot within {REBOOT_WAIT} s")
        while self.uptime is None or self.uptime < seconds:
            left = seconds - (self.uptime or 0)
            if self.watch(time.monotonic() + max(1, min(10, left))) == "lost":
                return "lost"
        self.event("uptime-reached", phase=self.phase, uptime_s=self.uptime, wanted_s=seconds)
        return "done"

    def dropped(self):
        """The sample stream stopped: wait for SSH and compare boot IDs."""
        before, last, phase, uptime = self.boot, self.last_time, self.phase, self.uptime
        self.stop_streams(wait=15)
        self.event("streams-stopped", phase=phase, last_sample=last, boot_id=before)
        self.last_domains(phase, before)
        started = time.monotonic()
        while (boot := self.boot_id()) is None:
            if time.monotonic() - started > WAIT_SSH:
                self.event("no-answer", phase=phase, waited_s=WAIT_SSH)
                return "lost"
            time.sleep(5)
        back = round(time.monotonic() - started)
        kind = "reset" if boot != before else "same"
        asked = self.rebooting and kind == "reset"
        if asked:
            self.rebooting = False
        name = "reboot" if asked else "reset" if kind == "reset" else "link-lost"
        self.event(name, phase=phase, last_sample=last, uptime_s=uptime, boot_before=before,
                   boot_after=boot, ssh_back_after_s=back)
        if kind == "reset":
            self.uptime = None
            self.event("kernel", phase=phase, release=self.kernel_release(), boot_id=boot)
            self.read_pmic()
            self.read_bootstatus()
            boot = self.read_tzlog(name, boot, before)
            if boot is None:
                self.event("no-answer", phase=phase, waited_s=WAIT_SSH)
                return "lost"
            self.check_cmdline(name)
            self.late_start(name)
            self.fix_freq(name)
            self.fix_idle(name)
            self.hold_latency(name)
            self.netconsole_on(name, boot)
            self.read_domains()
        self.start_streams(boot)
        return kind


def bench(*args):
    return subprocess.run(["bench", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True).stdout.strip()


def install_packages(run):
    present = run.laptop("for p in " + " ".join(PACKAGES) + "; do command -v $p; done",
                         check=False)
    missing = [p for p in PACKAGES if f"/{p}" not in present]
    if not missing:
        return
    sharing = "on" in bench("net", "share", "status").split()
    if not sharing:
        bench("net", "share", "on")
    run.event("install", packages=missing, sharing_turned_on=not sharing)
    try:
        run.laptop("sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q "
                   + " ".join(missing), timeout=1200)
    finally:
        if not sharing:
            bench("net", "share", "off")


def run_phase(run, name, seconds, label=None):
    """Run phase name for seconds and its idle; events and samples are under label (the phase
    name by default)."""
    kind, name = name, label or name
    device = "-"
    if kind in ("gpu", "cpu+gpu"):
        found = gpu_device(run.laptop("sudo vkmark -L", check=False))
        if found is None:
            run.event("phase-skipped", phase=name, reason="no Vulkan GPU device (vkmark -L)")
            return "done"
        run.event("gpu", phase=name, device=found[0], uuid=found[1])
        device = found[1]
    run.phase = name
    run.read_idle_usage()
    run.read_domains()
    run.event("phase-start", phase=name, seconds=seconds, uptime_s=run.uptime)
    load = run.remote(f"sudo python3 -I - _load {kind} {seconds} {device}")

    def relay():
        for line in load.stdout:
            run.event("load", phase=name, text=line.strip())
    threading.Thread(target=relay, daemon=True).start()
    result = run.watch(time.monotonic() + seconds + 3)
    try:
        load.wait(15)
    except subprocess.TimeoutExpired:
        load.kill()
    run.event("phase-end", phase=name, result=result)
    if result != "lost":
        run.read_domains(at="phase-end")
        run.phase = name + " idle"
        idle = run.watch(time.monotonic() + IDLE)
        result = "lost" if idle == "lost" else result
        if idle != "lost":
            run.read_idle_usage()
            run.read_domains()
    return result


def cmd_run(args):
    floor, cap = args.floor, args.cap
    if args.freq is not None:
        if floor is not None or cap is not None:
            raise Failure("--freq is --floor and --cap at once; give one or the other")
        floor = cap = args.freq
    phases = args.phase or ALL_PHASES
    times = getattr(args, "times", None)
    if times is None:
        return load_run(args, [(name, name, floor, n == 0) for n, name in enumerate(phases)],
                        cap, {})
    if times < 1:
        raise Failure("--times must be 1 or more")
    steps = [(name, f"{name} run {k}", floor, n == 0) for k in range(1, times + 1)
             for n, name in enumerate(phases)]
    return load_run(args, steps, cap, {"repeat": times})


def cmd_sweep(args):
    if len(args.phase) != 1:
        raise Failure("sweep runs one phase: give --phase once")
    phase = args.phase[0]
    steps = [(phase, f"{phase} floor {floor}", floor, False) for floor in args.floor]
    if len({label for _, label, _, _ in steps}) != len(steps):
        raise Failure("sweep floors repeat")
    return load_run(args, steps, args.cap, {"sweep": phase, "floors": args.floor})


def load_run(args, steps, cap, extra):
    """Run steps of (phase, label, floor spec, wait for --uptime first) in one run directory
    with cap."""
    uptime = getattr(args, "uptime", None)
    if os.geteuid() != 0:
        raise Failure(f"{args.command} needs root (the Pi's key and bench net share); run it "
                      "with sudo")
    user = json.loads(SETTINGS.read_text())["user"]
    folder = RUNS / datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    run = Run(folder, user)
    run.floor_spec, run.cap_spec = steps[0][2], cap
    run.idle_spec = getattr(args, "idle", None)
    run.idle_cpus = getattr(args, "idle_cpus", None)
    run.latency_us = getattr(args, "latency", None)
    run.cmdline = getattr(args, "cmdline", None)
    run.tz_classify = getattr(args, "tzlog", False) == "classify"
    run.tz_copy = getattr(args, "tzlog_copy", None)
    run.dtb = getattr(args, "dtb", None)
    run.late = late_names(run.cmdline)
    if run.idle_cpus is not None and run.idle_spec is None:
        raise Failure("--idle-cpus needs --idle wfi")
    boot = run.boot_id()
    if boot is None:
        raise Failure(f"the laptop does not answer SSH at {LAPTOP}")
    clock = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                           stdout=subprocess.PIPE, text=True).stdout.strip()
    run.event("start", phases=[label for _, label, _, _ in steps], minutes=args.minutes,
              note=args.note or "", floor=steps[0][2] or "", cap=cap or "", uptime=uptime or "",
              idle=run.idle_spec or "",
              idle_cpus=cpu_ranges(run.idle_cpus) if run.idle_cpus is not None else "",
              latency=run.latency_us if run.latency_us is not None else "",
              cmdline=run.cmdline or "", tzlog=getattr(args, "tzlog", False),
              tzlog_copy=f"0x{run.tz_copy:x}" if run.tz_copy is not None else "",
              **extra,
              kernel=run.laptop("uname -r").strip(), boot_id=boot, pi_clock_synced=clock,
              max_mhz=run.laptop("cat /sys/devices/system/cpu/cpufreq/policy*/"
                                 "cpuinfo_max_freq").split())
    run.start_usb_watch()
    try:
        if run.cmdline or run.dtb:
            boot = run.prepare_boot(boot)
            run.check_cmdline("cmdline")
        else:
            run.check_cmdline("start")
        run.start_late("start", run.phase)
        run.read_pmic()
        if getattr(args, "tzlog", False):
            boot = run.read_tzlog("start", boot)
            if boot is None:
                raise Failure("the laptop did not answer SSH again after the TZ log read")
        install_packages(run)
    except BaseException:
        run.remove_cmdline()
        run.restore_dtb()
        raise
    try:
        run.start_receiver()
        run.netconsole_on("start", boot)
        run.fix_freq("start")
        run.fix_idle("start")
        run.hold_latency("start")
        run.start_streams(boot)
        run.watch(time.monotonic() + 10)
        for name, label, floor, wait in steps:
            if floor != run.floor_spec:
                run.floor_spec = floor
                run.fix_freq("step")
            if wait and uptime is not None and run.wait_uptime(uptime, label) == "lost":
                run.event("stopped", reason="the laptop did not answer SSH again")
                break
            if run_phase(run, name, int(args.minutes * 60), label) == "lost":
                run.event("stopped", reason="the laptop did not answer SSH again")
                break
        run.event("end")
    finally:
        run.stop_streams()
        try:
            run.laptop("sudo pkill -f '^python3 -I - _load'; sudo pkill -x stress-ng; "
                       "sudo pkill -x vkmark; sudo pkill -f '^python3 -I - _latency'; "
                       "sudo pkill -f '^python3 -I - _genpd'",
                       timeout=20, check=False)
        except Failure:
            pass
        run.restore_freq()
        run.restore_idle()
        run.release_latency()
        run.netconsole_off()
        run.remove_cmdline()
        run.restore_dtb()
        run.stop_usb_watch()
        run.stop_receiver()
        run.close()
        text = summary(folder)
        (folder / "summary.txt").write_text(text)
        print(text)
    return 0


# The summary

def value(row, key):
    try:
        return float(row.get(key) or "")
    except ValueError:
        return None


def extreme(rows, key, pick):
    values = [v for v in (value(r, key) for r in rows) if v is not None]
    return pick(values) if values else None


def fmt(number, unit, digits=0):
    return "none" if number is None else f"{number:.{digits}f} {unit}".rstrip()


def summary(folder):
    folder = Path(folder)
    events = read_events(folder)
    path = folder / "samples.csv"
    rows = []
    if path.exists():
        with open(path, newline="") as samples:
            rows = list(csv.DictReader(samples))
    kernel = read_kernel(folder)
    start = next((e for e in events if e["kind"] == "start"), {})
    lines = [f"Load test {folder.name}",
             f"kernel {start.get('kernel', '?')}, phases {', '.join(start.get('phases', []))}, "
             f"{start.get('minutes', '?')} min each, {len(rows)} samples"]
    if start.get("note"):
        lines.append(f"note: {start['note']}")
    lines += limit_lines(events, start)
    lines += idle_lines(events, start)
    lines += latency_lines(events, start)
    lines += cmdline_lines(events, start)
    lines += tree_lines(events)
    lines += usb_lines(events)
    lines += domain_names_lines(events)
    lines += entered_lines(events)
    lines += netconsole_lines(events)
    lines += remoteproc_lines(kernel)
    lines += late_lines(events)
    lines += pwr_state_lines(kernel)
    lines += tz_first_lines(folder, events)
    lines += tz_copy_first_lines(folder, events)
    netconsole = read_netconsole(folder)
    freqs = [k for k in (rows[0] if rows else {}) if k.startswith("freq_")]
    for name in start.get("phases", []):
        lines += ["", f"{name}: {phase_title(name)}"]
        if start.get("sweep") and any(e["kind"] == "phase-start" and e["phase"] == name
                                      for e in events):
            lines.append(step_limits(events, name))
        skipped = [e for e in events if e["kind"] == "phase-skipped" and e["phase"] == name]
        if skipped:
            lines.append(f"  skipped: {skipped[0]['reason']}")
            continue
        load = [r for r in rows if r["phase"] == name]
        if not load:
            lines.append("  not run" if not any(e.get("phase") == name for e in events)
                         else "  no samples")
        else:
            ac = sorted({r["ac_online"] for r in load})
            lines.append(f"  {len(load)} samples, from {load[0]['time']} to {load[-1]['time']}, "
                         f"AC online {'/'.join(ac)}")
            lines.append("  highest clocks: " + ", ".join(
                f"{k[5:-4]} {fmt(extreme(load, k, max), 'MHz')}" for k in freqs))
            lines.append(f"  highest load average: {fmt(extreme(load, 'load1', max), '', 1)}")
            lines.append("  highest temperatures: " + ", ".join(
                f"{g} {fmt(extreme(load, f'temp_{g}_c', max), 'C', 1)}"
                for g in ("cpu", "gpu", "other")))
            lines.append(f"  lowest battery voltage: "
                         f"{fmt(extreme(load, 'bat_voltage_v', min), 'V', 3)}")
            power = extreme(load, "bat_power_w", lambda values: max(values, key=abs))
            lines.append(f"  highest battery power: {fmt(power, 'W', 1)}"
                         f", battery {fmt(extreme(load, 'bat_capacity', min), '%')} at the lowest")
        parts = (name + " wait", name, name + " idle")
        began = next((e for e in events if e["kind"] == "phase-start" and e["phase"] == name), {})
        if began.get("uptime_s") is not None:
            lines.append(f"  started at uptime {began['uptime_s']:.0f} s")
        lines += departure_lines([e for e in events if e.get("phase") in parts])
        lines += idle_usage_lines(events, (name, name + " idle"))
        lines += domain_usage_lines(events, (name, name + " idle"))
        lines += crash_lines(events, parts)
        stopped = {}
        for event in events:
            if event["kind"] == "streams-stopped":
                stopped = event
            if event.get("phase") not in parts:
                continue
            if event["kind"] == "reboot":
                lines.append(f"  rebooted for --uptime at {event['time']} (uptime "
                             f"{fmt(event.get('uptime_s'), 's')}), SSH back after "
                             f"{event['ssh_back_after_s']} s")
                lines += tz_copy_lines(folder, events, event)
            if event["kind"] == "load" and "exited" in event.get("text", ""):
                lines.append(f"  load: {event['text']}")
            elif event["kind"] == "link-lost":
                lines.append(f"  link lost at {event['time']}, same boot ID")
            elif event["kind"] == "reset":
                lines += reset_lines(event, rows, kernel, after(events, event, "pmic"),
                                     after(events, event, "kernel"),
                                     after(events, event, "freq-set"),
                                     after(events, event, "idle-set"),
                                     after(events, event, "latency-set"),
                                     after(events, event, "watchdog"),
                                     netconsole if netconsole_lines(events) else None,
                                     after(events, event, "netconsole-set"),
                                     usb_drop_of(events, event),
                                     any(e["kind"] == "usb-drop" for e in events))
                lines += tz_reset_lines(folder, events, event)
                lines += tz_copy_lines(folder, events, event)
            elif event["kind"] == "no-answer":
                lines += reset_lines(dict(event, last_sample=stopped.get("last_sample"),
                                          boot_before=stopped.get("boot_id")), rows, kernel)
        if not any(e["kind"] in ("reset", "no-answer") and e.get("phase") in parts
                   for e in events):
            lines.append("  no reset")
    if start.get("sweep"):
        lines += sweep_lines(events, start)
    if start.get("repeat"):
        lines += repeat_lines(events, start)
    resets = sum(e["kind"] == "reset" for e in events)
    lost = sum(e["kind"] == "no-answer" for e in events)
    totals = [f"{resets} reset{'s' if resets != 1 else ''}"] if resets else []
    totals += [f"no SSH answer after {lost} stop{'s' if lost != 1 else ''}"] if lost else []
    lines += ["", ", ".join(totals) if totals else "no reset in the load test"]
    return "\n".join(lines) + "\n"


def phase_title(name):
    """A phase's title; a sweep step ("bursts floor 1000000") gets its phase's title first."""
    kind, _, rest = name.partition(" ")
    return PHASES.get(name, f"{PHASES[kind]}, {rest}" if kind in PHASES and rest else name)


def set_limits(event):
    """(floor, cap) {policy: kHz} of a freq-set event (fixed_khz in runs before --floor)."""
    fixed = event.get("fixed_khz")
    return event.get("floor_khz", fixed) or {}, event.get("cap_khz", fixed) or {}


def policy_limits(event):
    floor, cap = set_limits(event)
    return ", ".join(f"{p} {limits_text(floor, cap, p)}" for p in event["before_khz"]
                     if p in floor or p in cap) + (
        "" if event["ok"] else f"; NOT TAKEN, reads {event['now_khz']}")


def limit_lines(events, start):
    """The CPU clock limits of the run, from the first freq-set event, and their restore."""
    options = " ".join(f"--{option} {start[option]}" for option in ("freq", "floor", "cap")
                       if start.get(option))
    if start.get("sweep"):
        options = " ".join(filter(None, ["--floor " + ",".join(map(str, start["floors"])),
                                         start.get("cap") and f"--cap {start['cap']}"]))
    if not options:
        return []
    first = next((e for e in events if e["kind"] == "freq-set"), None)
    if first is None or "error" in first:
        return [f"CPU clock limits ({options}): not set: "
                f"{(first or {}).get('error', 'no freq-set event')}"]
    out = [f"CPU clock limits ({options}): " + (
        "per step below" if start.get("sweep") else policy_limits(first))]
    out.append("  limits before the run (min-max): " + ", ".join(
        f"{p} {low / 1000:.1f}-{high / 1000:.1f} MHz" for p, (low, high)
        in first["before_khz"].items()))
    restored = next((e for e in events if e["kind"] == "freq-restored"), None)
    if restored is None:
        out.append("  limits not restored at the end")
    elif "error" in restored or not restored["ok"]:
        out.append(f"  restoring the limits failed: {restored.get('error', restored['now_khz'])}")
    else:
        out.append("  limits restored at the end")
    return out


def idle_set(events):
    """The first idle-set event that wrote the states, or None."""
    return next((e for e in events if e["kind"] == "idle-set" and "error" not in e), None)


def idle_lines(events, start):
    """The cpuidle states the run disabled, those disabled before it, and their restore."""
    if not start.get("idle"):
        return []
    head = f"CPU idle states (--idle {start['idle']})"
    first = next((e for e in events if e["kind"] == "idle-set"), None)
    if first is None or "error" in first:
        return [f"{head}: not set: {(first or {}).get('error', 'no idle-set event')}"]
    out = [f"{head}: disabled " + ", ".join(f"{s} {first['names'].get(s, '?')}"
                                            for s in first["disabled"])
           + f" on {first['cpus']} CPUs"
           + (f" (--idle-cpus {first['only']})" if first.get("only") else "")
           + ("" if first["ok"] else f"; NOT TAKEN, reads {first['now']}")]
    if first.get("groups"):
        limited = set(first["limited"])
        groups = []
        for policy, cpus in first["groups"].items():
            taken = len(limited & set(cpus))
            groups.append(f"{policy} (CPUs {cpu_ranges(cpus)}) " + (
                "WFI only" if taken == len(cpus) else "idle states as before" if not taken
                else f"WFI only on {taken} of {len(cpus)} CPUs"))
        out.append("  CPU groups: " + ", ".join(groups))
    before = [f"{cpu} {state}" for cpu, states in first["before"].items()
              for state, disable in states.items() if disable]
    out.append("  idle states disabled before the run: " + (", ".join(before) or "none"))
    restored = next((e for e in events if e["kind"] == "idle-restored"), None)
    if restored is None:
        out.append("  idle states not restored at the end")
    elif "error" in restored or not restored["ok"]:
        out.append(f"  restoring the idle states failed: {restored.get('error', 'not taken')}")
    else:
        out.append("  idle states restored at the end")
    return out


def idle_usage_lines(events, parts):
    """A phase's cpuidle entries per state over all CPUs, from the readings at its start, after
    its resets and at the end of its idle."""
    readings = [e for e in events if e["kind"] in ("idle-usage", "idle-set")
                and e.get("phase") in parts and "usage" in e]
    if not readings:
        return []
    counted, gap = idle_usage(readings)
    if counted is None:
        return ["  idle state entries: not counted (no two readings on one boot)"]
    first = idle_set(events) or {}
    names, disabled = first.get("names", {}), first.get("disabled", [])

    def line(who, counted, gap, off):
        return (f"  idle state entries, {who}: " + ", ".join(
            f"{state} {names.get(state, '?')}{' (disabled)' if state in off else ''} {entries}"
            for state, entries in counted.items())
            + ("; not counted before a reset" if gap else ""))
    out = [line("all CPUs", counted, gap, disabled)]
    limited = set(first.get("limited", []))
    for policy, cpus in first.get("groups", {}).items():
        counted, gap = idle_usage([{"boot": r["boot"], "usage": r["group_usage"][policy]}
                                   for r in readings if policy in r.get("group_usage", {})])
        if counted is not None:
            out.append(line(f"{policy} (CPUs {cpu_ranges(cpus)})", counted, gap,
                            disabled if limited & set(cpus) else []))
    return out


def latency_lines(events, start):
    """The CPU latency limit the run held."""
    if start.get("latency") in (None, ""):
        return []
    head = f"CPU latency limit (--latency {start['latency']})"
    first = next((e for e in events if e["kind"] == "latency-set"), None)
    if first is None or "error" in first:
        return [f"{head}: not held: {(first or {}).get('error', 'no latency-set event')}"]
    out = [f"{head}: held, reads {first['now_us']} us"
           + ("" if first["ok"] else " (NOT the limit asked)")]
    if not any(e["kind"] == "latency-released" for e in events):
        out.append("  latency limit not released at the end")
    return out


def cmdline_lines(events, start):
    """The kernel command line of every boot and, with --cmdline, whether each boot took
    ARGS and its module parameters read back."""
    reads = [e for e in events if e["kind"] == "cmdline" and "cmdline" in e]
    out = []
    if start.get("cmdline"):
        head = f"--cmdline {start['cmdline']}"
        first = next((e for e in events if e["kind"] == "cmdline"), None)
        if first is None or "error" in first:
            out.append(f"{head}: not checked: {(first or {}).get('error', 'no reading')}")
        else:
            params = ", ".join(
                f"{name}: no /sys/module entry, checked on /proc/cmdline" if p.get("cmdline_only")
                else f"{name} reads {p['reads']}" for name, p in first.get("params", {}).items())
            out.append(f"{head}: " + ("taken" if first["ok"] else "NOT TAKEN")
                       + (f"; {params}" if params else ""))
        bad = [e for e in reads if not e.get("ok", True)]
        out += [f"  NOT TAKEN on boot {e['boot']} ({e['why']})" for e in bad if e is not first]
        removed = next((e for e in events if e["kind"] == "cmdline-removed"), None)
        out.append("  GRUB drop-in " + (
            "not removed at the end" if removed is None else
            f"removal failed: {removed['error']}" if "error" in removed else
            "removed at the end"))
    lines = {}
    for e in reads:
        lines.setdefault(e["cmdline"], []).append(e["boot"])
    if len(lines) == 1:
        out.append(f"kernel command line, every boot: {next(iter(lines))}")
    elif lines:
        out.append("kernel command lines:")
        out += [f"  {', '.join(boots)}: {line}" for line, boots in lines.items()]
    return out


def tree_lines(events):
    """The device tree of the run's boots: the blob --dtb installed, the hash of the booted
    tree, and every boot whose tree or watched parameters differ from the first."""
    out = []
    dtb = next((e for e in events if e["kind"] == "dtb-set"), None)
    if dtb:
        out.append(f"--dtb {dtb['dtb']} (sha256 {dtb['sha256'][:16]}) installed and booted")
    reads = [e for e in events if e["kind"] == "cmdline" and e.get("tree")]
    if reads:
        first = reads[0]
        out.append(f"booted device tree (hash without /chosen): {first['tree'][:16]}, "
                   f"/boot/dtb {str(first.get('dtb_file'))[:16]}; watched parameters: "
                   + ", ".join(f"{n}={v}" for n, v in first.get("watched", {}).items()))
    out += [f"  DIFFERENT on boot {e['boot']} ({e.get('phase')}): " + "; ".join(e["differs"])
            for e in reads if e.get("same") is False]
    return out


def late_lines(events):
    """The late_boot remoteprocs the run started, per boot."""
    out = []
    for e in [e for e in events if e["kind"] == "late-start"]:
        if "error" in e:
            out.append(f"late start after {e['why']}: failed: {e['error']}")
            continue
        procs = "; ".join(f"{name} {p['before']} -> {p['after']}"
                          + (f" ({p['error']})" if "error" in p else "")
                          for name, p in e["remoteprocs"].items()) or "no such remoteproc"
        pending = (f"; still pending: {', '.join(e['pending'])}" if e["pending"] else "")
        out.append(f"late start on boot {e['boot']} at uptime {e['uptime_s']:.0f} s, "
                   f"{e['because']}{pending}: {procs}")
    return out


def pwr_state_lines(kernel):
    """The AOSS pwr_state messages the kernel logged (qcom_q6v5_pas.pwr_state): how many were
    sent per boot, and every error in full."""
    out = []
    for boot, lines in kernel.items():
        sent = [line for line in lines if "pwr_state" in line and "sent to AOSS" in line]
        errors = [line for line in lines if "pwr_state" in line and "AOSS error" in line]
        if sent or errors:
            out.append(f"AOSS pwr_state on boot {boot}: {len(sent)} sent, {len(errors)} "
                       "errors")
            out += [f"  {line}" for line in errors]
    return out


def entered_lines(events):
    """Whether CL4, CL5 and SS3 were each entered in the run, on every domain that has them."""
    readings = [e for e in events if e["kind"] == "domain-usage" and "domains" in e]
    if not readings:
        return []
    names, entries, _, _, _ = domain_counts(readings)
    if entries is None:
        return []
    parts = []
    for state in STATES:
        keys = [key for key, name in names.items() if name == state]
        if not keys:
            if state in ("cluster-cl4", "cluster-cl5"):
                parts.append(f"{state} not in the device tree")
            continue
        missing = [short_domain(key[0]) for key in keys if entries.get(key, 0) <= 0]
        parts.append(f"{state} " + (f"NOT entered on {', '.join(missing)}" if missing else
                                    f"entered on all {len(keys)} domains"))
    return ["states entered in the run: " + "; ".join(parts)]


def short_domain(domain):
    return domain.removeprefix("power-domain-")


def domain_names(reading):
    """{domain: [state names]} of a domain idle state reading."""
    return {domain: [info["name"] for _, info in sorted(states.items())]
            for domain, states in reading["domains"].items()}


def names_text(names):
    return "; ".join(f"{short_domain(domain)} {', '.join(states) or 'none'}"
                     for domain, states in names.items())


def netconsole_lines(events):
    """How netconsole was set at the start of the run."""
    first = next((e for e in events if e["kind"] == "netconsole-set"), None)
    if first is None:
        return []
    if not first["ok"]:
        return [f"netconsole: not set: {first.get('error') or first}"]
    settings = first.get("settings", {})
    return [f"netconsole: {settings.get('dev_name')} {settings.get('local_ip')} -> "
            f"{settings.get('remote_ip')}:{settings.get('remote_port')}, console log level "
            f"{first.get('level')} (was {first.get('level_before')})"]


def crash_lines(events, parts):
    """A phase's remoteproc crashes and the dumps copied for each."""
    out = []
    for crash in [e for e in events if e["kind"] == "crash" and e.get("phase") in parts]:
        done = next((e for e in events[events.index(crash) + 1:] if e["kind"] == "dumps"
                     and e.get("remoteproc") == crash["remoteproc"]
                     and e.get("boot") == crash.get("boot")), None)
        if done is None:
            what = "dump copy not finished"
        elif done["saved"]:
            what = "dump saved: " + ", ".join(f"dumps/{name} {size} B"
                                              for name, size in done["saved"].items())
        else:
            what = "no dump saved" + (f" ({'; '.join(done['errors'])})" if done["errors"]
                                      else "")
        out.append(f"  crash detected in {crash['remoteproc']} at {crash['time']}: {what}")
    return out


def remoteprocs(lines):
    """The remoteprocs a boot's kernel log reports available, in order."""
    found = []
    for line in lines:
        if AVAILABLE in line and "remoteproc" in line:
            name = line.split(AVAILABLE, 1)[0].rsplit(" ", 1)[-1]
            if name not in found:
                found.append(name)
    return found


def remoteproc_text(found):
    missing = [name for name in REMOTEPROCS if name not in found]
    return (", ".join(found) or "none") + (
        f"; {', '.join(missing)} not started" if missing else "")


def remoteproc_lines(kernel):
    """The remoteprocs of the first boot in the kernel log, and each later boot whose differ,
    so a run shows a device tree with a remoteproc disabled."""
    boots = [(boot, remoteprocs(lines)) for boot, lines in kernel.items() if boot]
    if not boots:
        return []
    first = boots[0][1]
    out = [f"remoteprocs in the kernel log: {remoteproc_text(first)}"]
    out += [f"  DIFFERENT on boot {boot}: {remoteproc_text(found)}" for boot, found in boots[1:]
            if found != first]
    return out


def tz_decoded(folder, event):
    """The decoded TZ log area of a tzlog event, or None if it read none."""
    path = Path(folder) / event.get("file", "")
    if "file" not in event or not path.is_file():
        return None
    return decode_tzlog(path.read_bytes())


def tz_result_text(folder, event):
    """What a TZ log read or a --tzlog copy arming did, in words: the pointer or the buffer,
    where that address is, the last stage that read (or was done) and, for one that did not
    finish, the stage whose line did not arrive. A reading with no stages recorded only says
    that it happened during the read."""
    result, pointer = event["result"], event.get("pointer")
    copy = event.get("kind") == "tzcopy"
    at = (f"buffer at {event['address']}" if copy
          else f"pointer 0x{TZ_LOG_POINTER:08x} reads {pointer}" if pointer
          else "pointer not read")
    area, last, missing = (event.get(key) for key in ("area_in", "last_stage", "missing_stage"))
    if area:
        at += ", an address in " + {"carve-out": f"the carve-out {area.get('name')}",
                                    "System RAM": "System RAM",
                                    "neither": "neither System RAM nor a carve-out"}[area["where"]]
    if last:
        at += f", last stage {'done' if copy else 'read'}: {last[0]} at {last[1]}"
    where = (f"in the stage {missing[0]} at {missing[1]}, whose line did not arrive" if missing
             else "during the read")
    if result == "read":
        decoded = tz_decoded(folder, event)
        return (f"read 0x{TZ_LOG_SIZE:x} bytes, {at}, {event['file']}: "
                + (tz_state_text(decoded) if decoded else "file missing"))
    if result == "pointer 0":
        return f"{at}: no TZ log area"
    if result == "classified":
        return f"{at}: stopped after the classification, the area was not read"
    if result == "armed":
        return f"buffer filled with the pattern and the copy armed ({at})"
    if result == "not kept":
        return f"written, but reading back differently: {'; '.join(event['differ'])} ({at})"
    if result == "refused":
        return f"refused ({at}): {event['error']}"
    if result == "faulted":
        return f"faulted {where} ({at}), exit status {event.get('status')}: {event['error']}"
    if result == "reset":
        return (f"the laptop reset {where} ({at}), boot ID {event['boot']} -> "
                f"{event['boot_after']}, SSH back after {event['ssh_back_after_s']} s")
    return f"no SSH answer within {event.get('waited_s')} s, lost {where} ({at})"


def tz_stop_lines(events, tz, indent):
    if tz["result"] in ("read", "pointer 0", "classified", "armed"):
        return []
    out = [f"{indent}TZ log {'copy' if tz['kind'] == 'tzcopy' else 'reads'} stopped for the "
           "rest of the run"]
    if tz["result"] == "reset":
        pmic = after(events, tz, "pmic")
        if pmic and "last" in pmic:
            out.append(f"{indent}PMIC after it: " + "; ".join(
                f"{key} {value}" for key, value in pmic["last"].items()))
    return out


def tz_first_lines(folder, events):
    """The TZ log's first read in the run (at the start)."""
    first = next((e for e in events if e["kind"] == "tzlog"), None)
    if first is None:
        return []
    out = [f"TZ log, first read ({first['why']}): {tz_result_text(folder, first)}"]
    decoded = tz_decoded(folder, first)
    if decoded and "resets" in decoded:
        out.append(f"  reset type/count per CPU: {tz_reset_text(decoded)}")
        if decoded["lines"]:
            out.append(f"  last ring buffer line: {decoded['lines'][-1]}")
    return out + tz_stop_lines(events, first, "  ")


def tz_reset_lines(folder, events, reset):
    """The TZ log read after a reset: what the read did, the reset type and count per CPU,
    whether the area kept the reading before the reset, the counters changed against the
    start reading and the last ring buffer lines not in the start reading."""
    reads = [e for e in events if e["kind"] == "tzlog"]
    if not reads:
        return []
    tz = after(events, reset, "tzlog")
    if tz is None:
        return ["  TZ log: not read after this reset"]
    out = [f"  TZ log after the reset: {tz_result_text(folder, tz)}"]
    now = tz_decoded(folder, tz)
    if now and "resets" in now:
        out.append(f"    reset type/count per CPU: {tz_reset_text(now)}")
        earlier = [d for d in (tz_decoded(folder, e) for e in reads[:reads.index(tz)])
                   if d and "resets" in d]
        if earlier:
            out.append(f"    kept the reading before the reset: {tz_survived(earlier[-1], now)}")
        start = tz_decoded(folder, reads[0])
        if start and "resets" in start and reads[0] is not tz:
            out += tz_against_lines(start, now, "the start reading")
    return out + tz_stop_lines(events, tz, "    ")


def tz_against_lines(base, now, name):
    """The counters of a decoded TZ log that changed against the decoded log base, and its
    last ring buffer lines that base does not have."""
    changes = tz_changes(base, now)
    out = [f"    counters changed against {name}:" + ("" if changes else " none")]
    out += [f"      {line}" for line in changes]
    seen = set(base["lines"])
    new = [line for line in now["lines"] if line not in seen]
    out.append(f"    last {TZ_LINES} ring buffer lines not in {name}:" + ("" if new else " none"))
    return out + [f"      {line}" for line in new[-TZ_LINES:]]


def tz_copy_first_lines(folder, events):
    """--tzlog copy: what arming the copy at the start of the run did."""
    first = next((e for e in events if e["kind"] == "tzcopy"), None)
    if first is None:
        return []
    return ([f"TZ log copy ({first['why']}): {tz_result_text(folder, first)}"]
            + tz_stop_lines(events, first, "  "))


def tz_copy_lines(folder, events, stop):
    """--tzlog copy after a reset or reboot: whether the buffer held a copy of the TZ log of
    the boot before, the pattern or neither, and what arming the copy again did. A copy
    shows its reset type and count per CPU and its last ring buffer lines; from the run's
    second copy on, the counters and lines that differ from the first copy."""
    copies = [e for e in events if e["kind"] == "tzcopy"]
    if not copies:
        return []
    tz = after(events, stop, "tzcopy")
    if tz is None:
        return ["  TZ log copy: buffer not read after this"]
    held = tz.get("buffer")
    out = ["  TZ log copy of the boot before: " + (
        f"copy arrived, {tz['file']}" if held == "copy"
        else "pattern still there, no copy arrived" if held == "pattern"
        else "neither a copy nor the pattern, first words " + " ".join(tz["first_words"])
        if held == "neither" else "buffer not read")]
    now = tz_decoded(folder, tz)
    if now:
        out.append(f"    {tz_state_text(now)}")
    if now and "resets" in now:
        out.append(f"    reset type/count per CPU: {tz_reset_text(now)}")
        event, first = next((e, d) for e in copies
                            if (d := tz_decoded(folder, e)) and "resets" in d)
        if event is not tz:
            out += tz_against_lines(first, now, "the first copy of the run")
        else:
            out.append(f"    last {TZ_LINES} ring buffer lines:"
                       + ("" if now["lines"] else " none"))
            out += [f"      {line}" for line in now["lines"][-TZ_LINES:]]
    out.append(f"    armed again: {tz_result_text(folder, tz)}")
    return out + tz_stop_lines(events, tz, "    ")


def domain_names_lines(events):
    """The domains' idle state names from the first domain reading, and each later reading
    whose names differ, so the summary shows which device tree the run ran on."""
    readings = [e for e in events if e["kind"] == "domain-usage" and "domains" in e]
    if not readings:
        return []
    first = domain_names(readings[0])
    out = [f"domain idle states: {names_text(first)}"]
    for reading in readings[1:]:
        names = domain_names(reading)
        if names != first:
            out.append(f"  DIFFERENT at {reading['time']} ({reading.get('phase', '?')}): "
                       f"{names_text(names)}")
    return out


def reading_time(reading):
    """When a domain reading was taken: its read_at, or the time of its event."""
    when = reading.get("read_at") or reading["time"]
    return datetime.datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ")


def domain_counts(readings):
    """(names {(domain, state): name}, entries, rejected, seconds, gap) between domain readings
    (in order) on the same boot: entries and rejected {(domain, state): count} summed, seconds
    the time they were counted over, gap True if a reset left a stretch uncounted; entries is
    None with no two readings on one boot."""
    names, usage, rejected = {}, [], []
    for reading in readings:
        flat_usage, flat_rejected = {}, {}
        for domain, states in reading["domains"].items():
            for state, info in states.items():
                key = (domain, state)
                names.setdefault(key, info["name"])
                flat_usage[key], flat_rejected[key] = info["usage"], info["rejected"]
        usage.append({"boot": reading["boot"], "usage": flat_usage})
        rejected.append({"boot": reading["boot"], "usage": flat_rejected})
    entries, gap = idle_usage(usage)
    refused, _ = idle_usage(rejected)
    seconds = sum((reading_time(later) - reading_time(earlier)).total_seconds()
                  for earlier, later in zip(readings, readings[1:])
                  if earlier["boot"] == later["boot"])
    return names, entries, refused or {}, seconds, gap


def rate_text(count, seconds):
    if not seconds:
        return "? /s"
    rate = count / seconds
    return f"{rate:.0f}/s" if rate >= 10 else f"{rate:.1f}/s"


def veto_counts(readings):
    """{(domain, reason): vetoes} between domain readings on the same boot, or None when the
    readings carry no veto counts."""
    if not any("vetoes" in r for r in readings):
        return None
    counted, _ = idle_usage([{"boot": r["boot"], "usage": {
        (domain, reason): count for domain, reasons in r.get("vetoes", {}).items()
        for reason, count in reasons.items()}} for r in readings])
    return counted or {}


def domain_shares(readings):
    """{(domain, state): share of the time counted} from the states' time counters (Time(ms)
    in pm_genpd), between readings on the same boot; {} when the readings carry no times."""
    if not all("time_ms" in info for r in readings for states in r["domains"].values()
               for info in states.values()):
        return {}
    times, _ = idle_usage([{"boot": r["boot"], "usage": {
        (domain, state): info["time_ms"] for domain, states in r["domains"].items()
        for state, info in states.items()}} for r in readings])
    _, _, _, seconds, _ = domain_counts(readings)
    if not times or not seconds:
        return {}
    return {key: ms / 1000 / seconds for key, ms in times.items()}


def domain_line(title, readings):
    """One summary line of the domain idle state entries, their rate and rejections, and the
    vetoes per domain and reason when the kernel counts them."""
    names, entries, refused, seconds, gap = domain_counts(readings)
    if entries is None:
        return f"  {title}: not counted (no two readings on one boot)"
    vetoes = veto_counts(readings)
    shares = domain_shares(readings)
    veto_text = ""
    if vetoes is not None:
        domains = sorted({domain for domain, _ in vetoes})
        veto_text = "; vetoes: " + (", ".join(
            f"{short_domain(domain)} " + " ".join(
                f"{reason} {vetoes.get((domain, reason), 0)}" for reason in VETO_REASONS)
            for domain in domains) or "none counted")
    stats_text = ""
    if any("stats" in r for r in readings):
        counted, _ = idle_usage([{"boot": r["boot"], "usage": {
            name: entry["count"] for name, entry in r.get("stats", {}).items()}}
            for r in readings])
        shown = [n for n in STATS_SHOWN if n in (counted or {})]
        stats_text = "; firmware sleeps: " + (", ".join(
            f"{n} {counted[n]} ({rate_text(counted[n], seconds)})" for n in shown) or "none")
    return (f"  {title} ({seconds:.0f} s counted): " + ", ".join(
        f"{short_domain(domain)} {names[(domain, state)]} completed {count} "
        f"({rate_text(count, seconds)}), requested "
        f"{count + refused.get((domain, state), 0)} "
        f"({rate_text(count + refused.get((domain, state), 0), seconds)}), refused "
        f"{refused.get((domain, state), 0)}"
        + (f", {100 * shares[(domain, state)]:.1f} % of the time"
           if (domain, state) in shares else "")
        for (domain, state), count in entries.items()) + veto_text + stats_text
        + ("; not counted across a reset" if gap else ""))


def domain_usage_lines(events, parts):
    """A phase's entries (and rejections) of each domain idle state and the entries per
    second, from the readings at its start, before and after its resets, at its end and at the
    end of its idle, counted within a boot. With a reading at the end of the load, the load and
    the idle after it get a line each; runs without one get one line for both."""
    readings = [e for e in events if e["kind"] == "domain-usage" and e.get("phase") in parts
                and "domains" in e]
    if not readings:
        return []
    name, idle = parts
    ends = [n for n, e in enumerate(readings) if e.get("at") == "phase-end"]
    if not ends:
        return [domain_line("domain idle entries", readings)]
    load = [e for e in readings if e["phase"] == name]
    rest = readings[ends[-1]:]
    return [domain_line("domain idle entries", load),
            domain_line("domain idle entries in the idle after it", rest)]


def step_limits(events, name):
    """The limits a sweep step ran with: the last freq-set before its phase-start."""
    current = None
    for event in events:
        if event["kind"] == "phase-start" and event["phase"] == name:
            break
        if event["kind"] == "freq-set" and event.get("why") != "reset":
            current = event
    if current is None or "error" in current:
        return f"  limits: not set: {(current or {}).get('error', 'no freq-set event')}"
    return "  limits: " + policy_limits(current)


def seconds_between(earlier, later):
    def when(text):
        return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
    return round((when(later) - when(earlier)).total_seconds())


def sweep_lines(events, start):
    """One line per sweep step: its floor, cap, resets and the seconds to the first, then the
    lowest floor with no reset."""
    lines = ["", f"sweep of {start['sweep']}, cap {start.get('cap') or 'none'}:"]
    clean = []
    for name, floor in zip(start["phases"], start["floors"]):
        began = next((e for e in events if e["kind"] == "phase-start" and e["phase"] == name),
                     None)
        if began is None:
            lines.append(f"  floor {floor}: not run")
            continue
        stops = [e for e in events if e["kind"] in ("reset", "no-answer")
                 and e.get("phase") in (name, name + " idle")]
        if not stops:
            clean.append(floor)
            lines.append(f"  floor {floor}: no reset")
            continue
        first = stops[0]
        last = first.get("last_sample") or next(
            (e["last_sample"] for e in reversed(events[:events.index(first)])
             if e["kind"] == "streams-stopped"), None)
        where = " in the idle" if first["phase"].endswith(" idle") else ""
        count = sum(e["kind"] == "reset" for e in stops)
        lost = " and no SSH answer" if any(e["kind"] == "no-answer" for e in stops) else ""
        lines.append(f"  floor {floor}: {count} reset{'s' if count != 1 else ''}{lost}, first "
                     f"{seconds_between(began['time'], last) if last else '?'} s after the "
                     f"step started{where}")
    if clean:
        lowest = min(clean, key=lambda f: {"min": 0, "max": float("inf")}.get(f, f))
        lines.append(f"lowest floor with no reset: {lowest}")
    else:
        lines.append("every floor reset")
    return lines


def when(text):
    """A UTC time of events.log ("2026-12-07T10:00:00Z", or with fractions of a second)."""
    return datetime.datetime.fromisoformat(text.rstrip("Z"))


def usb_windows(events):
    """[(kind, event, start, end)]: the stretches in which a laptop boot cycle is expected: from
    the last sample before each reset to its reset event, and from each reboot the run asked for
    to the event that saw the laptop back."""
    out = []
    for n, event in enumerate(events):
        if event["kind"] == "reset" and event.get("last_sample"):
            out.append(("reset", event, when(event["last_sample"]), when(event["time"])))
        elif event["kind"] == "reboot-asked":
            back = next((e for e in events[n + 1:] if e["kind"] in ("reboot", "kernel")), None)
            out.append(("reboot", event, when(event["time"]),
                        when(back["time"]) if back else datetime.datetime.max))
        elif event["kind"] in ("tzlog", "tzcopy") and event.get("result") == "reset":
            out.append(("reboot", event, when(event["time"]) - datetime.timedelta(seconds=90),
                        when(event["time"])))
    return out


def usb_drop_of(events, reset):
    """The first USB drop at or after a reset's last sample and before its reset event."""
    start, end = when(reset["last_sample"]), when(reset["time"])
    for event in events:
        if event["kind"] == "usb-drop" and start <= when(event["at"]) <= end:
            return event
    return None


def missed_resets(events):
    """The USB drops (laptop boot cycles) that no reset or asked reboot accounts for: resets
    the SSH check missed."""
    windows = usb_windows(events)
    out = []
    for event in events:
        if event["kind"] != "usb-drop":
            continue
        at = when(event["at"])
        if not any(start - datetime.timedelta(seconds=1) <= at <= end
                   for _, _, start, end in windows):
            out.append(event)
    return out


def usb_lines(events):
    """The boot cycles in the Pi's USB log against the resets and reboots the run counted."""
    drops = [e for e in events if e["kind"] == "usb-drop"]
    errors = [e for e in events if e["kind"] == "usb-watch" and "error" in e]
    if errors:
        return [f"USB log of the Pi: not followed: {errors[0]['error']}"]
    if not drops and not any(e["kind"] == "usb-watch" for e in events) and \
            not any(e["kind"] == "reset" for e in events):
        return []
    resets = sum(e["kind"] == "reset" for e in events)
    asked = sum(e["kind"] == "reboot-asked" for e in events)
    missed = missed_resets(events)
    out = [f"laptop boot cycles in the Pi's USB log: {len(drops)} ({resets} resets and {asked} "
           f"asked reboots counted by SSH; {len(missed)} more resets the SSH check missed)"]
    out += [f"  reset missed by the SSH check: USB drop at {e['at']} ({e.get('phase', '?')})"
            for e in missed]
    return out


def run_parts(start, k):
    labels = [label for label in start["phases"] if label.endswith(f" run {k}")]
    return labels, {label + part for label in labels for part in ("", " idle", " wait")}


def boots_not_counted(events, parts):
    """The boots of a run whose device tree or watched parameters differ from the first."""
    return [e for e in events if e["kind"] == "cmdline" and e.get("phase") in parts
            and e.get("same") is False]


def burst_seconds(events, label):
    """(seconds of bursts run in a phase, resets in them): up to the last sample before its
    first reset, or the whole phase."""
    began = next((e for e in events if e["kind"] == "phase-start" and e["phase"] == label), None)
    if began is None:
        return 0, 0
    resets = [e for e in events if e["kind"] == "reset" and e.get("phase") == label]
    missed = [e for e in missed_resets(events) if e.get("phase") == label]
    first = min([when(e["last_sample"]) for e in resets]
                + [when(e["at"]) for e in missed], default=None)
    if first is not None:
        return max(0, (first - when(began["time"])).total_seconds()), 1
    ended = next((e for e in events if e["kind"] == "phase-end" and e["phase"] == label), None)
    seconds = (when(ended["time"]) - when(began["time"])).total_seconds() if ended else \
        began.get("seconds", 0)
    return min(seconds, began.get("seconds", seconds)), 0


def rate_line(resets, seconds):
    if not seconds:
        return "no bursts run"
    if not resets:
        return f"no reset in {seconds:.0f} s of bursts"
    return (f"{resets} reset{'s' if resets != 1 else ''} in {seconds:.0f} s of bursts: one per "
            f"{seconds / resets:.0f} s")


def repeat_lines(events, start):
    """Per run of a repeat: the uptime at its start, its resets with the seconds from the start
    of its first phase and the uptime; then the runs with a reset, the median time to the
    first reset and the uptime at every reset."""
    times = start["repeat"]
    options = " ".join(f"--{o.replace('_', '-')} {start[o]}"
                       for o in ("floor", "cap", "uptime", "idle", "idle_cpus", "latency",
                                 "cmdline")
                       if start.get(o))
    lines = ["", f"repeat, {times} runs" + (f", {options}" if options else "") + ":"]
    firsts, uptimes, waiting = [], [], []
    total_resets, total_seconds, not_counted = 0, 0.0, []
    for k in range(1, times + 1):
        labels = [label for label in start["phases"] if label.endswith(f" run {k}")]
        began = next((e for e in events if e["kind"] == "phase-start"
                      and e["phase"] in labels), None)
        if began is None:
            lines.append(f"  run {k}: not run")
            continue
        parts = {label + part for label in labels for part in ("", " idle")}
        waits = {label + " wait" for label in labels}
        resets = [e for e in events if e["kind"] == "reset" and e.get("phase") in parts]
        waiting += [e for e in events if e["kind"] == "reset" and e.get("phase") in waits]
        text = [f"started at uptime {fmt(began.get('uptime_s'), 's')}"]
        for n, reset in enumerate(resets):
            after = seconds_between(began["time"], reset["last_sample"])
            if n == 0:
                firsts.append(after)
            uptimes.append(reset.get("uptime_s"))
            where = " in the idle" if reset["phase"].endswith(" idle") else ""
            text.append(f"reset {after} s after the start{where} (uptime "
                        f"{fmt(reset.get('uptime_s'), 's')})")
        if not resets:
            text.append("no reset")
        lost = [e for e in events if e["kind"] == "no-answer" and e.get("phase") in parts]
        text += ["no SSH answer"] if lost else []
        bursts = [label for label in labels if label.startswith("bursts")]
        if bursts:
            seconds, count = burst_seconds(events, bursts[0])
            text.append(rate_line(count, seconds))
        wrong = boots_not_counted(events, run_parts(start, k)[1])
        if wrong:
            not_counted.append(k)
            text.append("NOT COUNTED: boot " + wrong[0]["boot"] + " differs: "
                        + "; ".join(wrong[0]["differs"]))
        elif bursts:
            total_resets, total_seconds = total_resets + count, total_seconds + seconds
        lines.append(f"  run {k}: " + "; ".join(text))
    lines.append(f"{len(firsts)} of {times} runs reset" + (
        f"; median time to the first reset {statistics.median(firsts):.0f} s; uptime at each "
        "reset: " + ", ".join(fmt(u, "s") for u in uptimes) if firsts else ""))
    if waiting:
        lines.append(f"resets while waiting for the uptime: {len(waiting)} (uptime "
                     + ", ".join(fmt(e.get("uptime_s"), "s") for e in waiting) + ")")
    if total_seconds:
        lines.append("reset rate over the counted runs: " + rate_line(total_resets, total_seconds))
    if not_counted:
        lines.append("runs not counted (another device tree or parameters on a boot): "
                     + ", ".join(map(str, not_counted)))
    return lines


def departure_lines(events):
    """A phase's departures from the floor and cap: per policy, then the first few."""
    left = [e for e in events if e["kind"] == "freq-left"]
    if not left:
        return []
    back = [e for e in events if e["kind"] == "freq-back"]
    per = []
    for policy in sorted({e["policy"] for e in left}, key=lambda p: int(p[6:])):
        lowest = min([e["mhz"] for e in left if e["policy"] == policy]
                     + [e["lowest_mhz"] for e in back if e["policy"] == policy])
        times = sum(e["policy"] == policy for e in left)
        per.append(f"{policy} {times} time{'s' if times != 1 else ''}, lowest {lowest:.0f} MHz")
    out = ["  left the limits: " + ", ".join(per)]
    for event in left[:FREQ_LIST]:
        came = next((b for b in back if b["n"] == event["n"]), None)
        limits = event.get("limits") or f"fixed {event['fixed_mhz']:.0f} MHz"
        out.append(f"    {event['at']} {event['policy']} at {event['mhz']:.0f} MHz ({limits}), "
                   + (
                       f"back after {came['seconds']} s, lowest {came['lowest_mhz']:.0f} MHz"
                       if came else "not back in this phase"))
    if len(left) > FREQ_LIST:
        out.append(f"    and {len(left) - FREQ_LIST} more in events.log")
    return out


def after(events, event, kind):
    """The event of kind recorded after a reset event, before the next stop, or None."""
    for later in events[events.index(event) + 1:]:
        if later["kind"] == kind:
            return later
        if later["kind"] in ("streams-stopped", "reset"):
            return None
    return None


def reset_lines(event, rows, kernel, pmic=None, release=None, freq=None, idle=None,
                latency=None, watchdog=None, netconsole=None, netconsole_set=None,
                usb_drop=None, usb_watched=False):
    before = event["boot_before"]
    last = [r for r in rows if r["boot_id"] == before][-10:]
    if event["kind"] == "reset":
        uptime = event.get("uptime_s")
        head = (f"  RESET in {event['phase']}: last sample {event['last_sample']}"
                + (f" at uptime {uptime:.0f} s" if uptime is not None else "") + ", boot ID "
                f"{before} -> {event['boot_after']}, SSH back after {event['ssh_back_after_s']} s")
    else:
        head = (f"  NO ANSWER in {event['phase']}: last sample {event['last_sample']}, boot ID "
                f"{before}, no SSH within {event['waited_s']} s (off or hung)")
    out = [head]
    if event["kind"] == "reset" and usb_drop is not None:
        out.append(f"  USB drop at {usb_drop['at']}, "
                   f"{(when(usb_drop['at']) - when(event['last_sample'])).total_seconds():.1f} s "
                   "after the last sample")
    elif event["kind"] == "reset" and usb_watched:
        out.append("  USB drop: none in the Pi's USB log between the last sample and SSH")
    out.append("  last 10 samples:")
    if last:
        out.append("    " + ",".join(last[0]))
        out += ["    " + ",".join(r.values()) for r in last]
    out.append("  last 50 kernel log lines:")
    out += ["    " + line for line in kernel.get(before, [])[-50:]]
    if netconsole is not None:
        out.append(f"  last {NETCONSOLE_LINES} netconsole lines:")
        out += ["    " + line for line in netconsole.get(before, [])[-NETCONSOLE_LINES:]]
    if event["kind"] == "reset":
        out.append(f"  kernel after the reset: "
                   f"{release['release'] if release else 'not recorded'}")
        if freq is not None:
            out.append("  clock limits written again: " + (
                f"failed: {freq['error']}" if "error" in freq else
                "ok" if freq["ok"] else f"NOT TAKEN, reads {freq['now_khz']}"))
        if idle is not None:
            out.append("  idle states written again: " + (
                f"failed: {idle['error']}" if "error" in idle else
                "ok" if idle["ok"] else f"NOT TAKEN, reads {idle['now']}"))
        if latency is not None:
            out.append("  latency limit held again: " + (
                f"failed: {latency['error']}" if "error" in latency else
                "ok" if latency["ok"] else f"NOT TAKEN, reads {latency['now_us']} us"))
        if netconsole_set is not None:
            out.append("  netconsole set again: " + (
                "ok" if netconsole_set["ok"] else
                f"failed: {netconsole_set.get('error') or netconsole_set}"))
        if watchdog is not None:
            out.append("  watchdog bootstatus: " + (
                f"not read: {watchdog['error']}" if "error" in watchdog else
                f"{watchdog['bootstatus']} ("
                + ("the watchdog caused it)" if watchdog["bootstatus"] else "not the watchdog)")))
        if pmic is None:
            out.append("  PMIC: no reading after this reset")
        elif "error" in pmic:
            out.append(f"  PMIC: not read: {pmic['error']}")
        else:
            out.append(f"  PMIC, last power-off or reset (read {pmic['time']}, full log in "
                       f"events.log):")
            out += [f"    {key}: {value}" for key, value in pmic["last"].items()]
    return out


def cmd_report(args):
    sys.stdout.write(summary(args.dir))
    return 0


def cmd_pmic(args):
    if os.geteuid() != 0:
        raise Failure("pmic needs root (the Pi's key); run it with sudo")
    reading = pmic_reading(json.loads(SETTINGS.read_text())["user"])
    print("\n".join(pmic_lines(reading)))
    return 1 if "error" in reading else 0


class TzlogOption(argparse.Action):
    """--tzlog (tzlog is True), --tzlog classify ("classify") or --tzlog copy ADDRESS ("copy",
    and tzlog_copy is the address)."""

    def __call__(self, parser, namespace, values, option_string=None):
        address = None
        if values[:1] == ["copy"] and len(values) == 2:
            try:
                address = int(values[1], 0)
            except ValueError:
                pass
        if address is None and values not in ([], ["classify"]):
            parser.error("--tzlog takes nothing, classify, or copy ADDRESS")
        namespace.tzlog = "copy" if address is not None else values[0] if values else True
        namespace.tzlog_copy = address


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_sample"]:
        return laptop_sampler()
    if argv[:1] == ["_load"]:
        return laptop_load(argv[1], int(argv[2]), argv[3])
    if argv[:1] == ["_pmic"]:
        return laptop_pmic()
    if argv[:1] == ["_freq"]:
        return laptop_freq(argv[1:])
    if argv[:1] == ["_idle"]:
        return laptop_idle(argv[1:])
    if argv[:1] == ["_genpd"]:
        return laptop_genpd(argv[1:])
    if argv[:1] == ["_netconsole"]:
        return laptop_netconsole(argv[1:])
    if argv[:1] == ["_tzlog"]:
        return laptop_tzlog(argv[1:], sys.stdin)
    if argv[:1] == ["_latency"]:
        return laptop_latency(int(argv[1]))
    if argv[:1] == ["_params"]:
        return laptop_params(argv[1:])
    if argv[:1] == ["_late"]:
        return laptop_late(argv[1].split(","), int(argv[2]))
    parser = argparse.ArgumentParser(description="Load test of the Zenbook A14, run from the "
                                                 "Pi bench.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the phases and write a run directory; needs root")
    repeat = commands.add_parser("repeat", help="the same run several times in one run "
                                                "directory; needs root")
    repeat.add_argument("--times", type=int, required=True, help="how many runs")
    for command in (run, repeat):
        command.add_argument("--phase", action="append", choices=list(PHASES),
                             help="a phase to run (repeatable; all but idle by default)")
        command.add_argument("--minutes", type=float, default=30, help="minutes per phase (30)")
        command.add_argument("--freq", type=freq_spec,
                             help="hold the CPU clocks fixed: min or max (each policy's "
                                  "cpuinfo_min_freq or cpuinfo_max_freq) or KHZ (the highest "
                                  "available frequency not above it)")
        command.add_argument("--floor", type=freq_spec,
                             help="set only scaling_min_freq: min, max or KHZ, as for --freq")
        command.add_argument("--cap", type=freq_spec,
                             help="set only scaling_max_freq: min, max or KHZ, as for --freq")
        command.add_argument("--uptime", type=int,
                             help="start the first phase (of each run) when the laptop has been "
                                  "up this many seconds, rebooting it first if it has been up "
                                  "longer")
        command.add_argument("--idle", choices=["wfi"],
                             help="wfi: disable every cpuidle state but state 0 (WFI) on every "
                                  "CPU for the run")
        command.add_argument("--idle-cpus", type=cpu_list, metavar="LIST",
                             help="with --idle wfi: only these CPUs, a kernel CPU list such "
                                  "as 0-5,12 (all by default); the others keep their idle "
                                  "states")
        command.add_argument("--latency", type=latency_us, metavar="US",
                             help="hold the CPU latency limit (/dev/cpu_dma_latency) at US "
                                  "microseconds for the run")
        command.add_argument("--cmdline", type=cmdline_args, metavar="ARGS",
                             help="add ARGS to the laptop's kernel command line for the test "
                                  f"(a GRUB drop-in, {GRUB_DROPIN}), rebooting into it first; "
                                  "the drop-in is removed at the end")
        command.add_argument("--dtb", metavar="PATH",
                             help="a device tree blob on the laptop to boot for the test: "
                                  "installed as the running kernel's /boot/dtb (original kept), "
                                  "then a reboot; put back at the end")
        command.add_argument("--tzlog", nargs="*", action=TzlogOption, default=False,
                             metavar=("MODE", "ADDRESS"),
                             help="read TZ's diagnostic log in stages at the start and after "
                                  "every reset (every read so far reset the laptop); with "
                                  "classify, stop after the stage that says where the log's "
                                  "address is, before the log is read; with copy ADDRESS, do "
                                  "not read it in place: arm TZ's start-up copy of the log to "
                                  "the buffer at ADDRESS (outside System RAM) and read the "
                                  "buffer after every reset and reboot")
        command.add_argument("--note", help="a line for events.log, such as how the bench is "
                                            "powered")
    sweep = commands.add_parser("sweep", help="run one phase once per floor, in one run "
                                              "directory; needs root")
    sweep.add_argument("--phase", action="append", choices=list(PHASES), required=True,
                       help="the phase to run")
    sweep.add_argument("--minutes", type=float, required=True, help="minutes per floor")
    sweep.add_argument("--floor", type=floor_list, required=True,
                       help="floors in order, separated by commas: min, max or KHZ each")
    sweep.add_argument("--cap", type=freq_spec, help="scaling_max_freq for every step")
    sweep.add_argument("--note", help="a line for events.log")
    report = commands.add_parser("report", help="print the summary of a run directory again")
    report.add_argument("dir")
    commands.add_parser("pmic", help="print the PMIC's power-on and reset record; needs root")
    args = parser.parse_args(argv)
    try:
        return {"run": cmd_run, "repeat": cmd_run, "sweep": cmd_sweep, "report": cmd_report,
                "pmic": cmd_pmic}[args.command](args)
    except Failure as error:
        print(f"load-test: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
