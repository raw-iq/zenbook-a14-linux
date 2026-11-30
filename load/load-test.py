#!/usr/bin/env python3
"""Load test: does the Zenbook A14 reset under sustained or bursty full load?

Runs on the Pi from a copy of this repository under /srv/bench, as root, and reaches the laptop
over SSH at 10.42.0.2 (the bench's USB network) with the Pi's own key. Every measurement leaves
the laptop as it is taken: a sampler started on the laptop prints one sample a second and a
second connection streams the kernel log, and the Pi writes both as they arrive. A reset is
when both streams stop and the laptop answers SSH again with a new boot ID.

Commands:
  run [--phase P]... [--minutes N] [--note TEXT]   run the phases (all by default) and write
                                                   /srv/bench/load/<UTC time>/
  report DIR                                       print the summary of a run directory again

The same file runs on the laptop (sent over SSH on standard input) as the sampler and the load.
"""

import argparse
import collections
import csv
import datetime
import json
import os
import signal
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
          "cpu+gpu": "CPU and GPU together"}
IDLE = 120          # seconds idle after each phase
STALL = 5           # seconds without a sample before the streams count as stopped
WAIT_SSH = 300      # seconds to wait for SSH after the streams stop
BURST = 2           # seconds of full load, then as many idle, in the bursts phase
PACKAGES = ("stress-ng", "vkmark")
STRESS = ["stress-ng", "--cpu", "0", "--cpu-method", "matrixprod", "--quiet"]
COLUMNS = ["time", "phase", "boot_id", "uptime_s", "load1"]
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
        print(f"started {' and '.join(c.args[0] for c in children)}", flush=True)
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


def read_kernel(folder):
    """Kernel log lines per boot ID, in order."""
    boots, boot = collections.defaultdict(list), None
    path = Path(folder) / "kernel.log"
    for line in path.read_text(errors="replace").splitlines() if path.exists() else []:
        if " === dmesg boot_id=" in line:
            boot = line.split("boot_id=", 1)[1].split()[0]
        else:
            boots[boot].append(line)
    return boots


# On the Pi: the run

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
        self.last_sample = time.monotonic()
        self.streams = []
        self.writer = None
        self.samples = open(self.dir / "samples.csv", "a", newline="")
        self.kernel = open(self.dir / "kernel.log", "a", errors="replace")

    def close(self):
        self.samples.close()
        self.kernel.close()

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
        sampler = self.remote("python3 -I - _sample")
        kernel = subprocess.Popen(ssh_argv(self.user, "sudo dmesg -w"), stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, errors="replace")
        self.streams = [sampler, kernel]
        threading.Thread(target=self.read_samples, args=(sampler,), daemon=True).start()
        threading.Thread(target=self.read_kernel_stream, args=(kernel,), daemon=True).start()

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

    def dropped(self):
        """The sample stream stopped: wait for SSH and compare boot IDs."""
        before, last, phase = self.boot, self.last_time, self.phase
        self.stop_streams(wait=15)
        self.event("streams-stopped", phase=phase, last_sample=last, boot_id=before)
        started = time.monotonic()
        while (boot := self.boot_id()) is None:
            if time.monotonic() - started > WAIT_SSH:
                self.event("no-answer", phase=phase, waited_s=WAIT_SSH)
                return "lost"
            time.sleep(5)
        back = round(time.monotonic() - started)
        kind = "reset" if boot != before else "same"
        self.event("reset" if kind == "reset" else "link-lost", phase=phase, last_sample=last,
                   boot_before=before, boot_after=boot, ssh_back_after_s=back)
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


def run_phase(run, name, seconds):
    device = "-"
    if name in ("gpu", "cpu+gpu"):
        found = gpu_device(run.laptop("sudo vkmark -L", check=False))
        if found is None:
            run.event("phase-skipped", phase=name, reason="no Vulkan GPU device (vkmark -L)")
            return "done"
        run.event("gpu", phase=name, device=found[0], uuid=found[1])
        device = found[1]
    run.phase = name
    run.event("phase-start", phase=name, seconds=seconds)
    load = run.remote(f"sudo python3 -I - _load {name} {seconds} {device}")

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
        run.phase = name + " idle"
        idle = run.watch(time.monotonic() + IDLE)
        result = "lost" if idle == "lost" else result
    return result


def cmd_run(args):
    if os.geteuid() != 0:
        raise Failure("run needs root (the Pi's key and bench net share); run it with sudo")
    user = json.loads(SETTINGS.read_text())["user"]
    phases = args.phase or list(PHASES)
    folder = RUNS / datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    run = Run(folder, user)
    boot = run.boot_id()
    if boot is None:
        raise Failure(f"the laptop does not answer SSH at {LAPTOP}")
    clock = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                           stdout=subprocess.PIPE, text=True).stdout.strip()
    run.event("start", phases=phases, minutes=args.minutes, note=args.note or "",
              kernel=run.laptop("uname -r").strip(), boot_id=boot, pi_clock_synced=clock,
              max_mhz=run.laptop("cat /sys/devices/system/cpu/cpufreq/policy*/"
                                 "cpuinfo_max_freq").split())
    install_packages(run)
    run.start_streams(boot)
    try:
        run.watch(time.monotonic() + 10)
        for name in phases:
            if run_phase(run, name, int(args.minutes * 60)) == "lost":
                run.event("stopped", reason="the laptop did not answer SSH again")
                break
        run.event("end")
    finally:
        run.stop_streams()
        run.close()
        try:
            run.laptop("sudo pkill -f '^python3 -I - _load'; sudo pkill -x stress-ng; "
                       "sudo pkill -x vkmark", timeout=20, check=False)
        except Failure:
            pass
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
    freqs = [k for k in (rows[0] if rows else {}) if k.startswith("freq_")]
    for name in start.get("phases", []):
        lines += ["", f"{name}: {PHASES.get(name, name)}"]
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
        stopped = {}
        for event in events:
            if event["kind"] == "streams-stopped":
                stopped = event
            if event.get("phase") not in (name, name + " idle"):
                continue
            if event["kind"] == "load" and "exited" in event.get("text", ""):
                lines.append(f"  load: {event['text']}")
            elif event["kind"] == "link-lost":
                lines.append(f"  link lost at {event['time']}, same boot ID")
            elif event["kind"] == "reset":
                lines += reset_lines(event, rows, kernel)
            elif event["kind"] == "no-answer":
                lines += reset_lines(dict(event, last_sample=stopped.get("last_sample"),
                                          boot_before=stopped.get("boot_id")), rows, kernel)
        if not any(e["kind"] in ("reset", "no-answer") and e.get("phase") in (name, name + " idle")
                   for e in events):
            lines.append("  no reset")
    resets = sum(e["kind"] == "reset" for e in events)
    lost = sum(e["kind"] == "no-answer" for e in events)
    totals = [f"{resets} reset{'s' if resets != 1 else ''}"] if resets else []
    totals += [f"no SSH answer after {lost} stop{'s' if lost != 1 else ''}"] if lost else []
    lines += ["", ", ".join(totals) if totals else "no reset in the load test"]
    return "\n".join(lines) + "\n"


def reset_lines(event, rows, kernel):
    before = event["boot_before"]
    last = [r for r in rows if r["boot_id"] == before][-10:]
    if event["kind"] == "reset":
        head = (f"  RESET in {event['phase']}: last sample {event['last_sample']}, boot ID "
                f"{before} -> {event['boot_after']}, SSH back after {event['ssh_back_after_s']} s")
    else:
        head = (f"  NO ANSWER in {event['phase']}: last sample {event['last_sample']}, boot ID "
                f"{before}, no SSH within {event['waited_s']} s (off or hung)")
    out = [head, "  last 10 samples:"]
    if last:
        out.append("    " + ",".join(last[0]))
        out += ["    " + ",".join(r.values()) for r in last]
    out.append("  last 50 kernel log lines:")
    out += ["    " + line for line in kernel.get(before, [])[-50:]]
    return out


def cmd_report(args):
    sys.stdout.write(summary(args.dir))
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_sample"]:
        return laptop_sampler()
    if argv[:1] == ["_load"]:
        return laptop_load(argv[1], int(argv[2]), argv[3])
    parser = argparse.ArgumentParser(description="Load test of the Zenbook A14, run from the "
                                                 "Pi bench.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the phases and write a run directory; needs root")
    run.add_argument("--phase", action="append", choices=list(PHASES),
                     help="a phase to run (repeatable; all by default)")
    run.add_argument("--minutes", type=float, default=30, help="minutes per phase (30)")
    run.add_argument("--note", help="a line for events.log, such as how the bench is powered")
    report = commands.add_parser("report", help="print the summary of a run directory again")
    report.add_argument("dir")
    args = parser.parse_args(argv)
    try:
        return {"run": cmd_run, "report": cmd_report}[args.command](args)
    except Failure as error:
        print(f"load-test: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
