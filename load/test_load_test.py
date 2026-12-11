#!/usr/bin/env python3
"""Unit tests of load-test.py with made-up data; no SSH and no laptop."""

import contextlib
import csv
import hashlib
import importlib.util
import io
import json
import re
import shlex
import shutil
import struct
import subprocess
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("load_test", HERE / "load-test.py")
lt = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lt)

BOOT_A = "11111111-1111-1111-1111-111111111111"
BOOT_B = "22222222-2222-2222-2222-222222222222"
BOOT_C = "33333333-3333-3333-3333-333333333333"


def sample(boot=BOOT_A, mhz=3417.6, temp=70.0, volts=13.1, power=12.5, ac=1, mhz6=4032.0,
           mhz12=4032.0, uptime=100.0):
    return json.dumps({"boot": boot, "uptime": uptime, "load": 17.5,
                       "freq": {"policy0": mhz, "policy6": mhz6, "policy12": mhz12},
                       "temp": {"cpu": temp, "gpu": 40.0, "other": 35.0},
                       "bat": {"voltage": volts, "current": None, "power": power,
                               "capacity": 100.0}, "ac": ac})


VKMARK_L = """=== Physical Device 0 ===
    Vendor ID:      0x5143
    Device Name:    Adreno (TM) X2-90
    Device UUID:    5e36a0fcc7bcc8b9568eb146e6290302
=== Physical Device 1 ===
    Device Name:    llvmpipe (LLVM 22.1.8, 128 bits)
    Device UUID:    32362e322e342d317562756e74753161
"""


# PON log entries (state, event, data1, data0), as the PMIC writes them
POWER_KEY_BOOT = [(1, 0x0D, 0, 0), (1, 0x0F, 0, 1), (1, 0x08, 0, 0), (3, 0x0E, 0, 0)]
UVLO_OFF = [(4, 0x06, 0x00, 0x84), (4, 0x07, 0, 4), (0, 0x0C, 0xC0, 0x00),
            (0, 0x09, 0x40, 0x40), (0, 0x0A, 0, 0), (5, 0x01, 0x00, 0x87)]


def pon_raw(entries, start=0):
    """Raw SDAM 5 and 6 bytes of a PON log holding entries, the first written at FIFO byte start."""
    total = 2 * lt.FIFO_SIZE
    fifo = bytearray(total)
    for n, entry in enumerate(entries):
        for k, byte in enumerate(entry):
            fifo[(start + n * 4 + k) % total] = byte
    end = (start + len(entries) * 4) % total
    sdams = []
    for n in range(2):
        sdam = bytearray(lt.PON_LOG_LAST - lt.PON_LOG_FIRST + 1)
        sdam[lt.REG_FIFO_DATA_START - lt.PON_LOG_FIRST:] = \
            fifo[n * lt.FIFO_SIZE:(n + 1) * lt.FIFO_SIZE]
        sdams.append(sdam)
    sdams[0][lt.REG_SDAM_COUNT - lt.PON_LOG_FIRST] = 1
    sdams[0][lt.REG_PUSH_PTR - lt.PON_LOG_FIRST] = lt.REG_FIFO_DATA_START + end % lt.FIFO_SIZE
    sdams[0][lt.REG_PUSH_SDAM_NUM - lt.PON_LOG_FIRST] = end // lt.FIFO_SIZE
    return {"0x7440": sdams[0].hex(), "0x7540": sdams[1].hex()}


def entries(text):
    """A domain line written in the short notation "N (R, rejected M[, S % of the time])", as
    the summary writes it: completed, requested and refused."""
    def sub(m):
        n, rate, refused, share = int(m.group(1)), m.group(2), int(m.group(3)), m.group(4)
        if refused and rate != "? /s":
            raise ValueError("give the requested rate in full")
        return (f"completed {n} ({rate}), requested {n + refused} ({rate}), refused {refused}"
                + (f", {share}" if share else ""))
    return re.sub(r"(\d+) \(([^,()]+), rejected (\d+)(?:, ([\d.]+ % of the time))?\)", sub, text)


class Folder(unittest.TestCase):
    def setUp(self):
        self.dir = HERE / "test-work" / self.id().rsplit(".", 1)[-1]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.dir, True)

    def run_of(self, run):
        self.addCleanup(run.close)
        return run


class Samples(unittest.TestCase):
    def test_parse_sample(self):
        parsed = lt.parse_sample(sample())
        self.assertEqual(parsed["boot"], BOOT_A)
        row = lt.sample_row(parsed, "2026-11-30T19:00:00Z", "cpu")
        self.assertEqual(row["freq_policy0_mhz"], 3417.6)
        self.assertEqual(row["temp_cpu_c"], 70.0)
        self.assertEqual(row["bat_voltage_v"], 13.1)
        self.assertEqual(row["bat_current_a"], "")
        self.assertEqual(row["ac_online"], 1)
        self.assertEqual(row["phase"], "cpu")

    def test_not_samples(self):
        for line in ("", "Warning: Permanently added", "[1, 2]", '{"load": 1}', "{broken"):
            self.assertIsNone(lt.parse_sample(line), line)

    def test_zone_groups(self):
        self.assertEqual(lt.zone_group("cpu-1-2-0-thermal"), "cpu")
        self.assertEqual(lt.zone_group("cpullc-0-0-thermal"), "cpu")
        self.assertEqual(lt.zone_group("gpuss-0-thermal"), "gpu")
        self.assertEqual(lt.zone_group("gpu-3-2-thermal"), "gpu")
        self.assertEqual(lt.zone_group("qcom-battmgr-bat"), "other")
        self.assertEqual(lt.zone_group("ddr-0-thermal"), "other")

    def test_gpu_device(self):
        self.assertEqual(lt.gpu_device(VKMARK_L),
                         ("Adreno (TM) X2-90", "5e36a0fcc7bcc8b9568eb146e6290302"))
        only_cpu = VKMARK_L.split("=== Physical Device 1 ===")[1]
        self.assertIsNone(lt.gpu_device("=== Physical Device 0 ===" + only_cpu))
        self.assertIsNone(lt.gpu_device("MESA: error: Opening /dev/dri/renderD128 failed"))


class PmicLog(Folder):
    def test_decodes_entries_oldest_first(self):
        log = lt.pon_log(pon_raw(POWER_KEY_BOOT + UVLO_OFF + POWER_KEY_BOOT))
        self.assertEqual(log, POWER_KEY_BOOT + UVLO_OFF + POWER_KEY_BOOT)
        texts = [lt.pon_entry_text(e) for e in log]
        self.assertEqual(texts[4], "RESET reset trigger: PS_HOLD (PS_HOLD/MSM controlled "
                                   "shutdown) [0x0084]")
        self.assertEqual(texts[5], "RESET reset type: SHUTDOWN")
        self.assertEqual(texts[6], "FAULT fundamental reset: PON_PBL_STATUS XVDD, DVDD; "
                                   "S3_RESET_REASON none")
        self.assertEqual(texts[7], "FAULT FAULT_REASON1 UVLO (undervoltage lockout); "
                                   "FAULT_REASON2 RESTART_PON")
        self.assertEqual(texts[9], "OFF power-on trigger: KPDPWR_N (power key) [0x0087]")
        self.assertEqual(texts[-1], "ON power-on successful")

    def test_log_that_wraps_between_the_sdams(self):
        entries = (POWER_KEY_BOOT + UVLO_OFF) * 6     # 60 entries: more than the 58 that fit
        for start in (0, 100, 230):
            log = lt.pon_log(pon_raw(entries, start))
            self.assertEqual(len(log), 58)
            self.assertEqual(log, entries[-58:])

    def test_unknown_codes_and_bits_are_raw(self):
        text = [lt.pon_entry_text(e) for e in ((5, 0x01, 0x18, 0xC0), (4, 0x06, 0x21, 0xE3),
                                               (4, 0x07, 0, 2), (0, 0x09, 0x03, 0),
                                               (1, 0x2A, 0x12, 0x34), (9, 0x0E, 0, 0))]
        self.assertEqual(text[0], "OFF power-on trigger: SID 1 peripheral 0x8C interrupt 0, "
                                  "unknown [0x18C0]")
        self.assertEqual(text[1], "RESET reset trigger: SID 2 peripheral 0x1E interrupt 3, "
                                  "unknown [0x21E3]")
        self.assertEqual(text[2], "RESET reset type: unknown (2)")
        self.assertEqual(text[3], "FAULT FAULT_REASON1 none; FAULT_REASON2 unknown bit 0, "
                                  "unknown bit 1")
        self.assertEqual(text[4], "PON unknown event 0x2A, data 0x1234")
        self.assertEqual(text[5], "unknown state 0x09 power-on successful")

    def test_last_power_off(self):
        log = lt.pon_log(pon_raw(POWER_KEY_BOOT + UVLO_OFF + POWER_KEY_BOOT))
        self.assertEqual(lt.pmic_reasons(lt.last_cycle(log)), {
            "reset trigger": "PS_HOLD (PS_HOLD/MSM controlled shutdown) [0x0084]",
            "reset type": "SHUTDOWN",
            "faults": "FAULT_REASON1 UVLO (undervoltage lockout); FAULT_REASON2 RESTART_PON",
            "power-on trigger": "KPDPWR_N (power key) [0x0087]"})

    def test_restart_pon_alone_is_no_fault(self):
        quiet = [(4, 0x06, 0x00, 0x84), (4, 0x07, 0, 7), (0, 0x09, 0x40, 0x00),
                 (5, 0x01, 0x00, 0x85)]
        log = lt.pon_log(pon_raw(POWER_KEY_BOOT + quiet + POWER_KEY_BOOT))
        reasons = lt.pmic_reasons(lt.last_cycle(log))
        self.assertEqual((reasons["reset type"], reasons["faults"]), ("HARD_RESET", "none"))
        overtemp = (0, 0x09, 0x80, 0x00)
        self.assertTrue(lt.is_fault(overtemp))
        self.assertIn("OVERTEMP_STAGE3 (overtemperature)", lt.pon_entry_text(overtemp))

    def test_bad_pointer_and_laptop_error(self):
        raw = pon_raw(POWER_KEY_BOOT)
        sdam = bytearray.fromhex(raw["0x7440"])
        sdam[lt.REG_PUSH_PTR - lt.PON_LOG_FIRST] = 0x20
        raw["0x7440"] = sdam.hex()
        self.assertIn("unexpected log end", lt.decode_pmic({"boot": BOOT_A, "raw": raw})["error"])
        reading = lt.decode_pmic({"boot": BOOT_A, "error": "no regmap"})
        self.assertEqual(reading, {"boot": BOOT_A, "error": "no regmap"})
        self.assertIn("  not read: no regmap", lt.pmic_lines(reading))

    def test_read_regmap(self):
        path = self.dir / "registers"
        path.write_text("".join(f"{a:04x}: {a % 251:02x}\n" for a in range(0x10000)))
        raw = lt.read_regmap(path, (0x7400, 0x7500), 0x40, 0xBF)
        self.assertEqual(list(raw), ["0x7440", "0x7540"])
        self.assertEqual(bytes.fromhex(raw["0x7540"]),
                         bytes(a % 251 for a in range(0x7540, 0x75C0)))
        path.write_text("".join(f"{a:x}: 00\n" for a in range(0x10000)))
        with self.assertRaises(ValueError):
            lt.read_regmap(path, (0x7400,), 0x40, 0xBF)


# cpufreq as the A14 reads it, in kHz
POLICY0 = [355200, 902400, 1056000, 2208000, 3072000, 3225600, 3417600]
POLICY6 = [355200, 883200, 2188800, 3033600, 3225600, 3436800, 4032000]


def cpufreq():
    return {name: {"min": table[0], "max": table[-1], "available": table,
                   "min_now": table[0], "max_now": table[-1]}
            for name, table in (("policy0", POLICY0), ("policy6", POLICY6),
                                ("policy12", POLICY6))}


def cpuidle(cpus=4):
    """cpuidle as a boot leaves it: WFI and cpu-sleep-0 enabled on every CPU, no entries."""
    return {f"cpu{n}": {"state0": {"name": "WFI", "disable": 0, "usage": 0},
                        "state1": {"name": "cpu-sleep-0", "disable": 0, "usage": 0}}
            for n in range(cpus)}


def genpd():
    """The system and cluster domains as a boot leaves them: no entries."""
    out = {"power-domain-system": {"S0": {"name": "cluster-ss3", "usage": 0, "rejected": 0}}}
    for n in range(2):
        out[f"power-domain-cpu-cluster{n}"] = {"S0": {"name": "cluster-cl5", "usage": 0,
                                                      "rejected": 0}}
    return out


class FakeHolder:
    def __init__(self):
        self.killed = False

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


class FixedFrequency(Folder):
    def test_freq_spec(self):
        self.assertEqual(lt.freq_spec("max"), "max")
        self.assertEqual(lt.freq_spec("2400000"), 2400000)
        for bad in ("fast", "0", "-5", "2.4GHz"):
            with self.assertRaises(lt.argparse.ArgumentTypeError):
                lt.freq_spec(bad)

    def test_max_is_cpuinfo_max(self):
        policy = dict(cpufreq()["policy6"], available=POLICY6[:-1])
        self.assertEqual(lt.fixed_freq("max", policy), 4032000)

    def test_khz_is_highest_available_not_above(self):
        policy = cpufreq()["policy0"]
        self.assertEqual(lt.fixed_freq(3417600, policy), 3417600)
        self.assertEqual(lt.fixed_freq(9000000, policy), 3417600)
        self.assertEqual(lt.fixed_freq(3300000, policy), 3225600)
        self.assertEqual(lt.fixed_freq(2208000, policy), 2208000)
        self.assertEqual(lt.fixed_freq(2207999, policy), 1056000)
        with self.assertRaises(ValueError):
            lt.fixed_freq(300000, policy)

    def test_floor_list(self):
        self.assertEqual(lt.floor_list("355200, 1000000,max"), [355200, 1000000, "max"])
        with self.assertRaises(lt.argparse.ArgumentTypeError):
            lt.floor_list("1000000,,max")

    def test_departures_beyond_one_percent(self):
        fixed = {"policy0": 3417600, "policy6": 4032000}
        on = json.loads(sample(mhz=3417.6, mhz6=4000.0))     # 0.8 % off: still on
        self.assertEqual(lt.freq_departures(fixed, fixed, on), {})
        off = json.loads(sample(mhz=3072.0, mhz6=4032.0))
        self.assertEqual(lt.freq_departures(fixed, fixed, off), {"policy0": 3072.0})
        none = json.loads(sample(mhz=None))
        self.assertEqual(lt.freq_departures(fixed, fixed, none), {})

    def test_departures_from_floor_or_cap_alone(self):
        floor = {"policy0": 2208000, "policy6": 2188800, "policy12": 2188800}
        cap = {"policy0": 2208000, "policy6": 2188800, "policy12": 2188800}
        high = json.loads(sample(mhz=3417.6, mhz6=2200.0, mhz12=1000.0))
        self.assertEqual(lt.freq_departures(floor, {}, high), {"policy12": 1000.0})
        self.assertEqual(lt.freq_departures({}, cap, high), {"policy0": 3417.6})
        self.assertEqual(lt.freq_departures(floor, cap, high),
                         {"policy0": 3417.6, "policy12": 1000.0})

    def test_limits_text(self):
        self.assertEqual(lt.limits_text({"p": 2208000}, {"p": 2208000}, "p"), "fixed 2208.0 MHz")
        self.assertEqual(lt.limits_text({"p": 1056000}, {}, "p"), "floor 1056.0 MHz")
        self.assertEqual(lt.limits_text({}, {"p": 2208000}, "p"), "cap 2208.0 MHz")
        self.assertEqual(lt.limits_text({"p": 1056000}, {"p": 2208000}, "p"),
                         "floor 1056.0 MHz, cap 2208.0 MHz")

    def test_phase_title(self):
        self.assertEqual(lt.phase_title("bursts"), "CPU bursts")
        self.assertEqual(lt.phase_title("bursts floor 1000000"), "CPU bursts, floor 1000000")

    def test_laptop_writes_limits(self):
        root = self.dir / "cpufreq"
        for name, info in cpufreq().items():
            (root / name).mkdir(parents=True)
            for file, text in (("cpuinfo_min_freq", info["min"]),
                               ("cpuinfo_max_freq", info["max"]),
                               ("scaling_available_frequencies",
                                " ".join(map(str, info["available"])) + " "),
                               ("scaling_min_freq", info["min_now"]),
                               ("scaling_max_freq", info["max_now"])):
                (root / name / file).write_text(f"{text}\n")
        old, lt.CPUFREQ = lt.CPUFREQ, root
        self.addCleanup(setattr, lt, "CPUFREQ", old)
        self.assertEqual(lt.laptop_freq_read(), cpufreq())
        writes = []
        real = lt.Path.write_text

        def write(path, text):
            writes.append((path.parent.name, path.name, text))
            return real(path, text)
        lt.Path.write_text = write
        self.addCleanup(setattr, lt.Path, "write_text", real)
        lt.laptop_freq(["set", "policy0=3417600:3417600,policy6=4032000:4032000"])
        self.assertEqual(lt.laptop_freq_read()["policy0"]["min_now"], 3417600)
        self.assertEqual(lt.laptop_freq_read()["policy6"]["max_now"], 4032000)
        self.assertEqual(writes[:2], [("policy0", "scaling_min_freq", "3417600"),
                                      ("policy0", "scaling_max_freq", "3417600")])
        writes.clear()
        (root / "policy0" / "scaling_max_freq").write_text("1056000\n")
        (root / "policy0" / "scaling_min_freq").write_text("1056000\n")
        writes.clear()
        lt.laptop_freq(["set", "policy0=2208000:3417600"])     # minimum above the maximum
        self.assertEqual(writes, [("policy0", "scaling_max_freq", "3417600"),
                                  ("policy0", "scaling_min_freq", "2208000")])


class IdleStates(Folder):
    def test_wfi_disables_all_but_state_0(self):
        cpus = cpuidle(2)
        cpus["cpu1"]["state2"] = {"name": "cluster-sleep", "disable": 0, "usage": 5}
        self.assertEqual(lt.wfi_states(cpus), {"cpu0": {"state1": 1},
                                               "cpu1": {"state1": 1, "state2": 1}})
        self.assertEqual(lt.idle_names(cpus), {"state0": "WFI", "state1": "cpu-sleep-0",
                                               "state2": "cluster-sleep"})
        cpus["cpu0"]["state1"]["usage"] = 7
        self.assertEqual(lt.usage_totals(cpus), {"state0": 0, "state1": 7, "state2": 5})
        self.assertEqual(lt.wfi_states(cpus, [1]), {"cpu1": {"state1": 1, "state2": 1}})
        self.assertEqual(lt.usage_totals(cpus, [0]), {"state0": 0, "state1": 7})
        self.assertEqual(lt.group_usage({"cpus": cpus, "groups": {"policy0": [0],
                                                                  "policy1": [1]}}),
                         {"policy0": {"state0": 0, "state1": 7},
                          "policy1": {"state0": 0, "state1": 0, "state2": 5}})

    def test_cpu_list(self):
        self.assertEqual(lt.cpu_list("0-5,12"), [0, 1, 2, 3, 4, 5, 12])
        self.assertEqual(lt.cpu_list("7"), [7])
        self.assertEqual(lt.cpu_list("6-11,0"), [0, 6, 7, 8, 9, 10, 11])
        for bad in ("", "a", "5-3", "1,,2", "-1", "1-"):
            with self.assertRaises(lt.argparse.ArgumentTypeError):
                lt.cpu_list(bad)
        self.assertEqual(lt.cpu_ranges([12, 0, 1, 2, 4]), "0-2,4,12")
        self.assertEqual(lt.cpu_ranges(lt.cpu_list("6-17")), "6-17")

    def test_usage_between_readings_on_one_boot(self):
        a = {"boot": BOOT_A, "usage": {"state0": 100, "state1": 50}}
        b = {"boot": BOOT_A, "usage": {"state0": 160, "state1": 50}}
        c = {"boot": BOOT_B, "usage": {"state0": 5, "state1": 0}}
        d = {"boot": BOOT_B, "usage": {"state0": 25, "state1": 0}}
        self.assertEqual(lt.idle_usage([a, b]), ({"state0": 60, "state1": 0}, False))
        self.assertEqual(lt.idle_usage([a, c, d]), ({"state0": 20, "state1": 0}, True))
        self.assertEqual(lt.idle_usage([a, b, c, d]), ({"state0": 80, "state1": 0}, True))
        self.assertEqual(lt.idle_usage([a, c]), (None, True))
        self.assertEqual(lt.idle_usage([a]), (None, False))

    def test_laptop_reads_and_writes_idle_states(self):
        root = self.dir / "cpu"
        for cpu, states in cpuidle(2).items():
            for state, info in states.items():
                folder = root / cpu / "cpuidle" / state
                folder.mkdir(parents=True)
                for file in ("name", "disable", "usage"):
                    (folder / file).write_text(f"{info[file]}\n")
        (root / "cpu1" / "cpuidle" / "state1" / "usage").write_text("42\n")
        for policy, cpus in (("policy0", "0 1\n"), ("policy2", "2\n")):
            (root / "cpufreq" / policy).mkdir(parents=True)
            (root / "cpufreq" / policy / "related_cpus").write_text(cpus)
        (root / "cpu2").mkdir()         # a CPU without cpuidle
        old, lt.CPUS = lt.CPUS, root
        self.addCleanup(setattr, lt, "CPUS", old)
        reading = lt.laptop_idle_read()
        self.assertEqual(list(reading["cpus"]), ["cpu0", "cpu1"])
        self.assertEqual(reading["groups"], {"policy0": [0, 1], "policy2": [2]})
        self.assertEqual(reading["cpus"]["cpu1"]["state1"],
                         {"name": "cpu-sleep-0", "disable": 0, "usage": 42})
        from io import StringIO
        out, real = StringIO(), sys.stdout
        sys.stdout = out
        try:
            lt.main(["_idle", "set", "cpu0/state1=1,cpu1/state1=1"])
        finally:
            sys.stdout = real
        printed = json.loads(out.getvalue())
        self.assertEqual([printed["cpus"][c]["state1"]["disable"] for c in ("cpu0", "cpu1")],
                         [1, 1])
        self.assertEqual((root / "cpu0" / "cpuidle" / "state1" / "disable").read_text(), "1")
        self.assertEqual(printed["cpus"]["cpu0"]["state0"]["disable"], 0)


class LaptopReaders(Folder):
    def test_genpd_reading(self):
        root = self.dir / "pm_genpd"
        desc = "State  Latency(us)  Residency(us)  Name\nS0     {}  {}  {}\n"
        table = ("State  Time(ms)       Usage      Rejected   Above      Below      S2idle\n"
                 "S0     46002          {}       {}        4365       0          0\n")
        for name, state, usage, rejected in (
                ("power-domain-system", "7200 10150 cluster-ss3", 5587, 560),
                ("power-domain-cpu-cluster0", "4000 9000 cluster-cl5", 7361, 117),
                ("power-domain-cpu3", "0 0 cpu", 1, 0), ("cx", "", 0, 0)):
            (root / name).mkdir(parents=True)
            (root / name / "idle_states_desc").write_text(desc.format(*state.split()) if state
                                                          else "")
            (root / name / "idle_states").write_text(table.format(usage, rejected))
        old, lt.GENPD = lt.GENPD, root
        self.addCleanup(setattr, lt, "GENPD", old)
        self.assertEqual(lt.laptop_genpd_read()["domains"], {
            "power-domain-system": {"S0": {"name": "cluster-ss3", "usage": 5587,
                                           "rejected": 560, "time_ms": 46002}},
            "power-domain-cpu-cluster0": {"S0": {"name": "cluster-cl5", "usage": 7361,
                                                 "rejected": 117, "time_ms": 46002}}})
        lt.GENPD = self.dir / "none"
        with self.assertRaises(SystemExit):
            lt.laptop_genpd_read()

    def test_latency_holder_writes_and_holds(self):
        device = self.dir / "cpu_dma_latency"
        device.write_bytes(lt.struct.pack("i", 2000000000))
        old, lt.LATENCY = lt.LATENCY, device
        self.addCleanup(setattr, lt, "LATENCY", old)
        signals = {s: lt.signal.getsignal(s) for s in (lt.signal.SIGTERM, lt.signal.SIGHUP)}
        for sig, handler in signals.items():
            self.addCleanup(lt.signal.signal, sig, handler)

        class Gone:
            """Standard output whose reader goes away after the first heartbeat."""
            def __init__(self):
                self.lines = []

            def write(self, text):
                if text == "held" and "held" in self.lines:
                    raise BrokenPipeError
                self.lines.append(text)

            def flush(self):
                pass
        out, real = Gone(), sys.stdout
        sys.stdout = out
        try:
            self.assertEqual(lt.laptop_latency(5000, beat=0.01), 0)
        finally:
            sys.stdout = real
        self.assertEqual(json.loads(out.lines[0]), {"requested_us": 5000, "now_us": 5000})
        self.assertEqual(lt.struct.unpack("i", device.read_bytes()[:4])[0], 5000)
        self.assertIn("held", out.lines)
        self.assertEqual(lt.latency_us("5000"), 5000)
        for bad in ("-1", "x"):
            with self.assertRaises(lt.argparse.ArgumentTypeError):
                lt.latency_us(bad)


class FakeRun(lt.Run):
    """A run whose laptop is a script: boot IDs answered in turn, no SSH."""

    def __init__(self, folder, answers):
        super().__init__(folder, "tester")
        self.answers = list(answers)
        self.restarts = []
        self.cpufreq = cpufreq()
        self.releases = ["7.4.0-test"]
        self.freq_writes = []
        self.cpuidle, self.idle_boot, self.idle_writes = cpuidle(), BOOT_A, []
        self.genpd, self.watchdog, self.holders = genpd(), "0", []
        self.latency_now = None         # what the laptop reads back; None: as asked
        self.netconsole_calls, self.printk = [], 4
        self.tz = []        # (status, stage lines, other output) answered in turn; then
        self.tz_modes = []  # pointer 0, or for copy every stage done; the modes asked for
        self.params_calls, self.param_values, self.late_calls = [], {}, 0
        self.cmdline_now = "BOOT_IMAGE=/boot/vmlinuz ro quiet"

    def params_script(self, *names):
        """The laptop's command line and module parameters: what self.params says (as the
        kernel would read --cmdline back, unless set otherwise)."""
        self.params_calls.append(names)
        return {"boot": self.idle_boot, "cmdline": self.cmdline_now,
                "params": {name: self.param_values.get(name) for name in names},
                "no_entry": [n for n in names if n.startswith("kvm_arm.")]}

    def late_script(self):
        self.late_calls += 1
        return 0, {"boot": self.idle_boot, "uptime_s": 90.2, "because": "uptime 90 s",
                   "pending": ["16e0000.interconnect"], "providers": 30,
                   "remoteprocs": {name: {"before": "offline", "after": "running"}
                                   for name in self.late}}, ""

    def start_usb_watch(self):
        pass

    def tzlog_script(self, *mode):
        self.tz_modes.append(mode)
        if self.tz:
            return self.tz.pop(0)
        if mode[:1] == ("copy",):
            buffer = int(mode[1], 16)
            stages = [("check", buffer)] + [stage[:2] for stage in lt.tz_copy_stages(
                buffer, 0x1000, False)]
            return 0, [dict({"boot": self.idle_boot, "stage": stage, "address": address,
                             "kept": True}, **({"next": list(stages[n + 1])}
                                               if n + 1 < len(stages) else {}))
                       for n, (stage, address) in enumerate(stages)], ""
        return 0, [{"boot": self.idle_boot, "stage": "pointer",
                    "address": lt.TZ_LOG_POINTER, "pointer": 0}], ""

    def start_receiver(self):
        self.receiver, self.pi_ip = "listening", "10.42.0.1"

    def stop_receiver(self):
        self.receiver = None

    def netconsole_script(self, *args):
        """netconsole as the laptop sets it: the level goes to what is asked."""
        self.netconsole_calls.append(args)
        reading = {"boot": self.idle_boot, "level_before": self.printk}
        if args[0] == "on":
            reading.update(settings=dict(lt.netconsole_settings(
                "enx020000000002", "10.42.0.2", args[1], "02:00:00:00:00:01", args[2])),
                enabled=True)
        self.printk = int(args[-1])
        return dict(reading, level=self.printk)

    def latency_holder(self, us):
        self.holders.append(FakeHolder())
        return self.holders[-1], {"requested_us": us,
                                  "now_us": us if self.latency_now is None else self.latency_now}

    def genpd_script(self):
        """Each call counts 5 entries into each cluster state, none into the system state, and
        1 rejection of each."""
        for domain, states in self.genpd.items():
            for info in states.values():
                info["usage"] += 0 if domain.endswith("system") else 5
                info["rejected"] += 1
        return json.loads(json.dumps({"boot": self.idle_boot, "domains": self.genpd}))

    def bootstatus(self):
        return self.watchdog

    def kernel_release(self):
        return self.releases[0]

    def freq_script(self, *args):
        if args[0] == "set":
            self.freq_writes.append(args[1])
            for item in args[1].split(","):
                name, _, limits = item.partition("=")
                low, high = (int(v) for v in limits.split(":"))
                self.cpufreq[name].update(min_now=low, max_now=high)
        return json.loads(json.dumps(self.cpufreq))

    def idle_script(self, *args):
        """Each call counts 10 entries per CPU into every enabled state."""
        if args[0] == "set":
            self.idle_writes.append(args[1])
            for item in args[1].split(","):
                where, _, value = item.partition("=")
                cpu, _, state = where.partition("/")
                self.cpuidle[cpu][state]["disable"] = int(value)
        for states in self.cpuidle.values():
            for info in states.values():
                info["usage"] += 0 if info["disable"] else 10
        return json.loads(json.dumps({"boot": self.idle_boot, "cpus": self.cpuidle,
                                      "groups": {"policy0": [0, 1], "policy2": [2, 3]}}))

    def reboot(self, boot=BOOT_B):
        """A boot restores the default limits and idle states."""
        self.cpufreq, self.cpuidle, self.idle_boot = cpufreq(), cpuidle(), boot
        self.genpd = genpd()

    def pmic(self):
        return lt.decode_pmic({"boot": self.answers[0],
                               "raw": pon_raw(POWER_KEY_BOOT + UVLO_OFF + POWER_KEY_BOOT)})

    def boot_id(self):
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def start_streams(self, boot):
        self.restarts.append(boot)
        self.last_sample = time.monotonic()

    def stop_streams(self, wait=0):
        pass


class ResetDetection(Folder):
    def setUp(self):
        super().setUp()
        self.old = lt.STALL, lt.WAIT_SSH
        lt.STALL, lt.WAIT_SSH = 0.2, 1
        self.addCleanup(lambda: setattr(lt, "STALL", self.old[0]) or
                        setattr(lt, "WAIT_SSH", self.old[1]))
        self.sleep = lt.time.sleep
        lt.time.sleep = lambda s: self.sleep(min(s, 0.05))
        self.addCleanup(setattr, lt.time, "sleep", self.sleep)

    def feed(self, run, boot, count):
        for _ in range(count):
            run.take_sample(sample(boot=boot))

    def test_stream_stops_and_new_boot_id_is_a_reset(self):
        run = self.run_of(FakeRun(self.dir, [None, None, BOOT_B]))
        run.phase = "cpu"
        self.feed(run, BOOT_A, 3)
        last = run.last_time
        self.assertEqual(run.watch(time.monotonic() + 5, tick=0.05), "reset")
        events = lt.read_events(self.dir)
        self.assertEqual([e["kind"] for e in events],
                         ["streams-stopped", "reset", "kernel", "pmic", "watchdog", "cmdline",
                          "domain-usage"])
        self.assertEqual(events[4]["bootstatus"], 0)
        self.assertEqual(events[2]["release"], "7.4.0-test")
        reset = events[1]
        self.assertEqual((reset["boot_before"], reset["boot_after"]), (BOOT_A, BOOT_B))
        self.assertEqual((reset["phase"], reset["last_sample"]), ("cpu", last))
        self.assertEqual(events[3]["last"]["power-on trigger"], "KPDPWR_N (power key) [0x0087]")
        self.assertEqual(events[3]["phase"], "cpu")
        self.assertEqual(run.restarts, [BOOT_B])

    def test_same_boot_id_is_not_a_reset(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.phase = "gpu"
        self.feed(run, BOOT_A, 2)
        self.assertEqual(run.watch(time.monotonic() + 0.4, tick=0.05), "done")
        kinds = [e["kind"] for e in lt.read_events(self.dir)]
        self.assertIn("link-lost", kinds)
        self.assertNotIn("reset", kinds)
        self.assertNotIn("pmic", kinds)

    def test_no_answer_is_lost(self):
        run = self.run_of(FakeRun(self.dir, [None, None, None]))
        self.feed(run, BOOT_A, 1)
        self.assertEqual(run.watch(time.monotonic() + 5, tick=0.05), "lost")
        self.assertEqual(lt.read_events(self.dir)[-1]["kind"], "no-answer")

    def test_reset_records_kernel_and_rewrites_fixed_freq(self):
        run = self.run_of(FakeRun(self.dir, [None, BOOT_B]))
        run.floor_spec = run.cap_spec = "max"
        run.fix_freq("start")
        self.assertEqual(run.floor, {"policy0": 3417600, "policy6": 4032000,
                                     "policy12": 4032000})
        self.assertEqual(run.cap, run.floor)
        run.phase = "bursts"
        self.feed(run, BOOT_A, 2)
        run.reboot()
        run.releases = ["7.4.0-other"]
        self.assertEqual(run.watch(time.monotonic() + 5, tick=0.05), "reset")
        self.assertEqual(run.cpufreq["policy0"]["min_now"], 3417600)
        run.restore_freq()
        self.assertEqual(run.cpufreq, cpufreq())
        events = lt.read_events(self.dir)
        self.assertEqual([e["kind"] for e in events], [
            "freq-set", "streams-stopped", "reset", "kernel", "pmic", "watchdog", "cmdline",
            "freq-set", "domain-usage", "freq-restored"])
        self.assertEqual(events[3]["release"], "7.4.0-other")
        self.assertEqual((events[7]["why"], events[7]["ok"]), ("reset", True))
        self.assertEqual(events[0]["before_khz"]["policy6"], [355200, 4032000])

    def test_no_freq_writes_nothing(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.fix_freq("start")
        run.restore_freq()
        run.fix_idle("start")
        run.read_idle_usage()
        run.restore_idle()
        self.assertEqual((run.freq_writes, run.idle_writes), ([], []))
        self.assertFalse((self.dir / "events.log").exists())

    def test_reset_rewrites_idle_states_and_restores_them(self):
        run = self.run_of(FakeRun(self.dir, [None, BOOT_B]))
        run.cpuidle["cpu3"]["state1"]["disable"] = 1        # disabled before the run
        run.idle_spec = "wfi"
        run.fix_idle("start")
        self.assertEqual(run.idle_writes, ["cpu0/state1=1,cpu1/state1=1,cpu2/state1=1,"
                                           "cpu3/state1=1"])
        run.phase = "bursts"
        self.feed(run, BOOT_A, 2)
        run.reboot()
        self.assertEqual(run.watch(time.monotonic() + 5, tick=0.05), "reset")
        self.assertTrue(all(s["state1"]["disable"] for s in run.cpuidle.values()))
        run.restore_idle()
        self.assertEqual(run.idle_writes[-1], "cpu0/state1=0,cpu1/state1=0,cpu2/state1=0,"
                                              "cpu3/state1=1")
        events = lt.read_events(self.dir)
        self.assertEqual([e["kind"] for e in events], [
            "idle-set", "streams-stopped", "reset", "kernel", "pmic", "watchdog", "cmdline",
            "idle-set", "domain-usage", "idle-restored"])
        first, again = events[0], events[7]
        self.assertEqual((first["why"], first["ok"], first["disabled"], first["cpus"]),
                         ("start", True, ["state1"], 4))
        self.assertEqual(first["names"], {"state0": "WFI", "state1": "cpu-sleep-0"})
        self.assertEqual(first["before"]["cpu3"], {"state0": 0, "state1": 1})
        self.assertEqual((again["why"], again["ok"], again["boot"], again["phase"]),
                         ("reset", True, BOOT_B, "bursts"))
        self.assertTrue(events[7]["ok"])

    def test_idle_cpus_limits_the_cpus(self):
        run = self.run_of(FakeRun(self.dir, [None, BOOT_B]))
        run.idle_spec, run.idle_cpus = "wfi", [2, 3]
        run.fix_idle("start")
        self.assertEqual(run.idle_writes, ["cpu2/state1=1,cpu3/state1=1"])
        self.assertEqual([run.cpuidle[c]["state1"]["disable"] for c in sorted(run.cpuidle)],
                         [0, 0, 1, 1])
        run.phase = "bursts"
        self.feed(run, BOOT_A, 2)
        run.reboot()
        self.assertEqual(run.watch(time.monotonic() + 5, tick=0.05), "reset")
        self.assertEqual(run.idle_writes[-1], "cpu2/state1=1,cpu3/state1=1")
        run.restore_idle()
        self.assertEqual(run.idle_writes[-1], "cpu2/state1=0,cpu3/state1=0")
        first = lt.read_events(self.dir)[0]
        self.assertEqual((first["cpus"], first["limited"], first["only"]), (2, [2, 3], "2-3"))
        self.assertEqual(first["groups"], {"policy0": [0, 1], "policy2": [2, 3]})
        # two calls (read, set); the set's 10 entries miss the disabled state on CPUs 2-3
        self.assertEqual(first["group_usage"], {"policy0": {"state0": 40, "state1": 40},
                                                "policy2": {"state0": 40, "state1": 20}})

    def test_idle_cpus_without_states(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.idle_spec, run.idle_cpus = "wfi", [3, 4, 5]
        with self.assertRaises(lt.Failure):
            run.fix_idle("start")
        self.assertIn("--idle-cpus: CPUs 4-5 have no cpuidle states",
                      lt.read_events(self.dir)[0]["error"])
        self.assertEqual(run.idle_writes, [])

    def test_reset_holds_latency_again_and_reads_bootstatus(self):
        run = self.run_of(FakeRun(self.dir, [None, BOOT_B]))
        run.latency_us, run.watchdog = 5000, "32"
        run.hold_latency("start")
        first = run.holders[0]
        run.phase = "bursts"
        self.feed(run, BOOT_A, 2)
        run.reboot()
        self.assertEqual(run.watch(time.monotonic() + 5, tick=0.05), "reset")
        self.assertTrue(first.killed)
        self.assertEqual(len(run.holders), 2)
        run.release_latency()
        self.assertTrue(run.holders[1].killed)
        events = lt.read_events(self.dir)
        self.assertEqual([e["kind"] for e in events], [
            "latency-set", "streams-stopped", "reset", "kernel", "pmic", "watchdog", "cmdline",
            "latency-set", "domain-usage", "latency-released"])
        self.assertEqual((events[0]["why"], events[0]["now_us"], events[0]["ok"]),
                         ("start", 5000, True))
        self.assertEqual(events[5]["bootstatus"], 32)
        self.assertEqual((events[7]["why"], events[7]["ok"]), ("reset", True))
        self.assertEqual(events[8]["boot"], BOOT_B)

    def test_latency_start_failures(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.latency_us, run.latency_now = 5000, 0       # another holder asks for less
        with self.assertRaises(lt.Failure):
            run.hold_latency("start")
        run.hold_latency("reset")                       # after a reset, an event only
        run.latency_holder = lambda us: (_ for _ in ()).throw(lt.Failure("no reading"))
        with self.assertRaises(lt.Failure):
            run.hold_latency("start")
        run.watchdog = "x"
        run.read_bootstatus()
        events = lt.read_events(self.dir)
        self.assertEqual([(e["kind"], e.get("ok"), e.get("error")) for e in events], [
            ("latency-set", False, None), ("latency-set", False, None),
            ("latency-set", None, "no reading"), ("watchdog", None,
                                                  "invalid literal for int() with base 10: 'x'")])

    def test_idle_start_failures(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.idle_spec = "wfi"
        run.cpuidle = {"cpu0": {"state0": {"name": "WFI", "disable": 0, "usage": 0}}}
        with self.assertRaises(lt.Failure):
            run.fix_idle("start")
        self.assertIn("no cpuidle state besides state 0", lt.read_events(self.dir)[0]["error"])
        run.cpuidle = cpuidle()
        run.idle_script = lambda *args: {"boot": BOOT_A, "cpus": cpuidle()}   # writes ignored
        with self.assertRaises(lt.Failure):
            run.fix_idle("start")
        self.assertFalse(lt.read_events(self.dir)[1]["ok"])
        run.fix_idle("reset")            # after a reset, an event and no error
        self.assertEqual(lt.read_events(self.dir)[2]["why"], "reset")

    def test_unknown_khz_stops_the_start(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.floor_spec = 100000
        with self.assertRaises(lt.Failure):
            run.fix_freq("start")
        self.assertIn("--floor 100000: no available frequency",
                      lt.read_events(self.dir)[0]["error"])

    def test_floor_above_cap_stops_the_start(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.floor_spec, run.cap_spec = "max", 2208000
        with self.assertRaises(lt.Failure):
            run.fix_freq("start")
        self.assertIn("floor above cap", lt.read_events(self.dir)[0]["error"])
        self.assertEqual(run.freq_writes, [])

    def test_floor_or_cap_alone_keeps_the_other_limit(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.cap_spec = 2208000
        run.fix_freq("start")
        self.assertEqual(run.freq_writes[-1], "policy0=355200:2208000,policy6=355200:2188800,"
                                              "policy12=355200:2188800")
        self.assertEqual(run.floor, {})
        run.cap_spec, run.floor_spec = None, 1000000
        run.fix_freq("step")
        self.assertEqual(run.freq_writes[-1], "policy0=902400:3417600,policy6=883200:4032000,"
                                              "policy12=883200:4032000")
        self.assertEqual(run.cap, {})
        run.restore_freq()
        self.assertEqual(run.cpufreq, cpufreq())
        set_events = [e for e in lt.read_events(self.dir) if e["kind"] == "freq-set"]
        self.assertEqual([(e["why"], e["floor"], e["cap"]) for e in set_events],
                         [("start", "", 2208000), ("step", 1000000, "")])

    def test_left_and_back(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.floor_spec = run.cap_spec = "max"
        run.fix_freq("start")
        run.phase = "cpu"
        for mhz, mhz6 in ((3417.6, 4032.0), (2208.0, 4032.0), (1056.0, 3033.6),
                          (3417.6, 3033.6), (3417.6, 4032.0), (3072.0, 4032.0)):
            run.take_sample(sample(mhz=mhz, mhz6=mhz6))
        events = [e for e in lt.read_events(self.dir) if e["kind"].startswith("freq-")][1:]
        self.assertEqual([(e["kind"], e["policy"]) for e in events], [
            ("freq-left", "policy0"), ("freq-left", "policy6"), ("freq-back", "policy0"),
            ("freq-back", "policy6"), ("freq-left", "policy0")])
        self.assertEqual((events[0]["mhz"], events[2]["lowest_mhz"]), (2208.0, 1056.0))
        self.assertEqual(events[2]["n"], events[0]["n"])

    def test_samples_keep_coming(self):
        run = self.run_of(FakeRun(self.dir, []))
        self.feed(run, BOOT_A, 1)
        self.assertEqual(run.watch(time.monotonic() + 0.1, tick=0.05), "done")
        self.assertFalse((self.dir / "events.log").exists())


class PhaseRun(Folder):
    def test_idle_usage_at_phase_start_and_end_of_idle(self):
        class Load:
            stdout = iter(())

            def wait(self, timeout=None):
                return 0
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.remote = lambda command: Load()
        run.watch = lambda until, tick=1.0: "done"
        run.idle_spec = "wfi"
        run.fix_idle("start")
        self.assertEqual(lt.run_phase(run, "bursts", 60, "bursts run 1"), "done")
        events = [e for e in lt.read_events(self.dir) if e["kind"] != "load"]
        self.assertEqual([(e["kind"], e["phase"]) for e in events[1:]], [
            ("idle-usage", "bursts run 1"), ("domain-usage", "bursts run 1"),
            ("phase-start", "bursts run 1"), ("phase-end", "bursts run 1"),
            ("domain-usage", "bursts run 1"),
            ("idle-usage", "bursts run 1 idle"), ("domain-usage", "bursts run 1 idle")])
        self.assertEqual(events[5]["at"], "phase-end")
        self.assertEqual(lt.idle_usage([events[1], events[-2]]),
                         ({"state0": 40, "state1": 0}, False))


class UptimeRun(FakeRun):
    """A laptop whose uptime advances by each watch window, which reboots when asked (if it
    obeys) and resets at the uptimes in resets_at."""

    def __init__(self, folder, uptime, resets_at=(), obeys=True):
        super().__init__(folder, [BOOT_A])
        self.clock, self.resets_at, self.obeys = uptime, list(resets_at), obeys
        self.boots, self.pending, self.windows = [BOOT_B, BOOT_C], False, []
        self.take_sample(sample(uptime=self.clock))

    def laptop(self, command, timeout=60, check=True):
        if command == "sudo systemctl reboot" and self.obeys:
            self.pending = True
        return ""

    def watch(self, until, tick=1.0):
        window = max(0.0, until - time.monotonic())
        self.windows.append(window)
        if self.pending or self.resets_at and self.clock + window >= self.resets_at[0]:
            if self.pending:
                self.pending = False
            else:
                self.take_sample(sample(boot=self.boot, uptime=self.resets_at.pop(0)))
            self.answers, self.clock = [self.boots.pop(0)], 30.0
            return self.dropped()
        self.clock += window
        self.take_sample(sample(boot=self.boot, uptime=self.clock))
        return "done"


class UptimeWait(Folder):
    def kinds(self):
        return [e["kind"] for e in lt.read_events(self.dir)]

    def test_up_too_long_reboots_then_waits(self):
        run = self.run_of(UptimeRun(self.dir, 5000.0))
        self.assertEqual(run.wait_uptime(3600, "bursts run 1"), "done")
        self.assertEqual(self.kinds(), ["reboot-asked", "streams-stopped", "reboot", "kernel",
                                        "pmic", "watchdog", "cmdline", "domain-usage",
                                        "uptime-reached"])
        events = lt.read_events(self.dir)
        self.assertEqual((events[0]["uptime_s"], events[0]["phase"]),
                         (5000.0, "bursts run 1 wait"))
        self.assertEqual((events[2]["uptime_s"], events[2]["boot_after"]), (5000.0, BOOT_B))
        self.assertGreaterEqual(events[-1]["uptime_s"], 3600)
        self.assertLess(events[-1]["uptime_s"], 3611)
        self.assertFalse(run.rebooting)
        self.assertLessEqual(max(run.windows[2:]), 10.5)

    def test_reboot_for_the_uptime_reads_the_tz_log_copy(self):
        run = self.run_of(UptimeRun(self.dir, 5000.0))
        run.event("start", phases=["idle"], minutes=1, kernel="k", boot_id=BOOT_A)
        run.tz_copy, run.tz_on = TZ_BUFFER, True        # armed at the start of the run
        self.assertEqual(run.wait_uptime(3600, "idle"), "done")
        self.assertEqual(self.kinds(), ["start", "reboot-asked", "streams-stopped", "reboot",
                                        "kernel", "pmic", "watchdog", "tzcopy", "cmdline",
                                        "domain-usage", "uptime-reached"])
        copy = lt.read_events(self.dir)[7]
        self.assertEqual((copy["why"], copy["boot"], copy["boot_before"], copy["result"]),
                         ("reboot", BOOT_B, BOOT_A, "armed"))
        self.assertEqual(run.tz_modes, [("copy", "0xd8100000", "read")])
        run.close()
        self.assertIn("  TZ log copy of the boot before: buffer not read\n"
                      "    armed again: buffer filled with the pattern and the copy armed "
                      "(buffer at 0xd8100000, last stage done: arm at 0x146807b8)\n",
                      lt.summary(self.dir))

    def test_up_too_short_waits_without_reboot(self):
        run = self.run_of(UptimeRun(self.dir, 40.0))
        self.assertEqual(run.wait_uptime(120, "bursts"), "done")
        self.assertEqual(self.kinds(), ["uptime-reached"])
        self.assertGreaterEqual(lt.read_events(self.dir)[-1]["uptime_s"], 120)

    def test_reset_while_waiting_is_a_reset(self):
        run = self.run_of(UptimeRun(self.dir, 5000.0, resets_at=[52.0]))
        self.assertEqual(run.wait_uptime(120, "bursts run 2"), "done")
        self.assertEqual(self.kinds(), ["reboot-asked", "streams-stopped", "reboot", "kernel",
                                        "pmic", "watchdog", "cmdline", "domain-usage",
                                        "streams-stopped", "reset", "kernel", "pmic", "watchdog",
                                        "cmdline", "domain-usage", "uptime-reached"])
        reset = lt.read_events(self.dir)[9]
        self.assertEqual((reset["phase"], reset["uptime_s"], reset["boot_after"]),
                         ("bursts run 2 wait", 52.0, BOOT_C))

    def test_no_reboot_is_an_error(self):
        run = self.run_of(UptimeRun(self.dir, 5000.0, obeys=False))
        old = lt.REBOOT_WAIT
        lt.REBOOT_WAIT = 30
        self.addCleanup(setattr, lt, "REBOOT_WAIT", old)
        with self.assertRaises(lt.Failure):
            run.wait_uptime(120, "bursts")


class Commands(Folder):
    """run and sweep against a FakeRun: the steps, their floors and the limits written."""

    def setUp(self):
        super().setUp()
        settings = self.dir / "settings.json"
        settings.write_text('{"user": "tester"}')
        self.phases, test = [], self

        class CommandRun(FakeRun):
            def __init__(self, folder, user):
                super().__init__(folder, [BOOT_A])
                test.run = self

            def laptop(self, command, timeout=60, check=True):
                return "7.4.0-test" if command == "uname -r" else "3417600 4032000 4032000"

            def watch(self, until, tick=1.0):
                return "done"

            def wait_uptime(self, seconds, label):
                test.phases.append(("wait", seconds, label))
                return "done"

        def run_phase(run, name, seconds, label=None):
            self.phases.append((name, seconds, label, run.floor_spec, run.cap_spec,
                                dict(run.floor), dict(run.cap), run.idle_spec))
            return "done"
        for name, value in (("SETTINGS", settings), ("RUNS", self.dir / "runs"),
                            ("Run", CommandRun), ("run_phase", run_phase),
                            ("install_packages", lambda run: None)):
            self.addCleanup(setattr, lt, name, getattr(lt, name))
            setattr(lt, name, value)
        self.addCleanup(setattr, lt.os, "geteuid", lt.os.geteuid)
        lt.os.geteuid = lambda: 0
        self.addCleanup(setattr, lt.subprocess, "run", lt.subprocess.run)
        lt.subprocess.run = lambda *a, **k: type("Done", (), {"stdout": "yes\n"})()
        self.addCleanup(setattr, sys, "stdout", sys.stdout)
        sys.stdout = open(self.dir / "stdout", "w")
        self.addCleanup(sys.stdout.close)

    def test_sweep_steps_through_the_floors(self):
        self.assertEqual(lt.main(["sweep", "--phase", "bursts", "--minutes", "10", "--floor",
                                  "355200,1000000,max", "--cap", "4032000"]), 0)
        self.assertEqual([p[:5] for p in self.phases], [
            ("bursts", 600, "bursts floor 355200", 355200, 4032000),
            ("bursts", 600, "bursts floor 1000000", 1000000, 4032000),
            ("bursts", 600, "bursts floor max", "max", 4032000)])
        self.assertEqual(self.phases[1][5], {"policy0": 902400, "policy6": 883200,
                                             "policy12": 883200})
        self.assertEqual(self.phases[2][5], {"policy0": 3417600, "policy6": 4032000,
                                             "policy12": 4032000})
        self.assertEqual(self.phases[2][6], self.phases[2][5])
        self.assertEqual(self.run.freq_writes[-1], "policy0=355200:3417600,"
                                                   "policy6=355200:4032000,"
                                                   "policy12=355200:4032000")
        events = lt.read_events(self.run.dir)
        self.assertEqual(events[0]["phases"], ["bursts floor 355200", "bursts floor 1000000",
                                               "bursts floor max"])
        self.assertEqual(events[0]["floors"], [355200, 1000000, "max"])
        self.assertEqual([e["why"] for e in events if e["kind"] == "freq-set"],
                         ["start", "step", "step"])

    def test_freq_is_floor_and_cap(self):
        self.assertEqual(lt.main(["run", "--phase", "cpu", "--minutes", "1", "--freq",
                                  "2208000"]), 0)
        self.assertEqual(self.phases[0][:5], ("cpu", 60, "cpu", 2208000, 2208000))
        self.assertEqual(lt.main(["run", "--phase", "bursts", "--cap", "2200000"]), 0)
        self.assertEqual(self.phases[1][3:5], (None, 2200000))
        self.assertEqual(self.phases[1][6]["policy0"], 1056000)

    def test_run_reads_the_tz_log_first_with_tzlog(self):
        self.assertEqual(lt.main(["run", "--phase", "bursts", "--minutes", "1", "--tzlog"]), 0)
        kinds = [e["kind"] for e in lt.read_events(self.run.dir)]
        self.assertEqual(kinds[:5], ["start", "cmdline", "pmic", "tzlog", "netconsole-set"])
        self.assertEqual(lt.read_events(self.run.dir)[3]["why"], "start")

    def test_tzlog_classify_stops_the_reader_at_the_classification(self):
        self.assertEqual(lt.main(["run", "--phase", "bursts", "--minutes", "1", "--tzlog"]), 0)
        self.assertFalse(self.run.tz_classify)
        self.assertIs(lt.read_events(self.run.dir)[0]["tzlog"], True)
        self.assertEqual(lt.main(["run", "--phase", "bursts", "--minutes", "1", "--tzlog",
                                  "classify"]), 0)
        self.assertTrue(self.run.tz_classify)
        starts = [e for e in lt.read_events(self.run.dir) if e["kind"] == "start"]
        self.assertEqual(starts[-1]["tzlog"], "classify")

    def test_tzlog_copy_arms_the_copy_at_the_start(self):
        self.assertEqual(lt.main(["run", "--phase", "bursts", "--minutes", "1", "--tzlog",
                                  "copy", "0xd8100000", "--note", "armed"]), 0)
        self.assertEqual((self.run.tz_copy, self.run.tz_classify), (TZ_BUFFER, False))
        self.assertEqual(self.run.tz_modes, [("copy", "0xd8100000", "fill")])
        events = lt.read_events(self.run.dir)
        self.assertEqual((events[0]["tzlog"], events[0]["tzlog_copy"], events[0]["note"]),
                         ("copy", "0xd8100000", "armed"))
        self.assertEqual((events[3]["kind"], events[3]["result"], events[3]["address"]),
                         ("tzcopy", "armed", "0xd8100000"))
        self.assertNotIn("boot_before", events[3])
        self.assertIn("TZ log copy (start): buffer filled with the pattern and the copy armed "
                      "(buffer at 0xd8100000, last stage done: arm at 0x146807b8)\n",
                      lt.summary(self.run.dir))
        for bad in (["copy"], ["copy", "there"], ["copy", "1", "2"], ["read"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as err:
                lt.main(["run", "--phase", "bursts", "--tzlog", *bad])
            self.assertIn("--tzlog takes nothing, classify, or copy ADDRESS", err.getvalue())

    def test_run_leaves_the_tz_log_alone_by_default(self):
        self.assertEqual(lt.main(["run", "--phase", "bursts", "--minutes", "1"]), 0)
        kinds = [e["kind"] for e in lt.read_events(self.run.dir)]
        self.assertNotIn("tzlog", kinds)
        self.assertEqual(kinds[:4], ["start", "cmdline", "pmic", "netconsole-set"])

    def test_sweep_stops_at_a_floor_above_the_cap(self):
        self.assertEqual(lt.main(["sweep", "--phase", "bursts", "--minutes", "1", "--floor",
                                  "1000000,max", "--cap", "3500000"]), 1)
        self.assertEqual([p[2] for p in self.phases], ["bursts floor 1000000"])
        self.assertEqual(self.run.cpufreq, cpufreq())
        self.assertIn("  floor max: not run\n", lt.summary(self.run.dir))

    def test_repeat_waits_before_each_run(self):
        self.assertEqual(lt.main(["repeat", "--times", "3", "--phase", "bursts", "--minutes",
                                  "30", "--cap", "2200000", "--uptime", "120"]), 0)
        self.assertEqual([p[:3] for p in self.phases], [
            ("wait", 120, "bursts run 1"), ("bursts", 1800, "bursts run 1"),
            ("wait", 120, "bursts run 2"), ("bursts", 1800, "bursts run 2"),
            ("wait", 120, "bursts run 3"), ("bursts", 1800, "bursts run 3")])
        self.assertEqual(self.phases[1][4], 2200000)
        start = lt.read_events(self.run.dir)[0]
        self.assertEqual((start["repeat"], start["uptime"], start["phases"][2]),
                         (3, 120, "bursts run 3"))

    def test_repeat_passes_idle_on(self):
        self.assertEqual(lt.main(["repeat", "--times", "3", "--phase", "bursts", "--minutes",
                                  "30", "--uptime", "120", "--idle", "wfi"]), 0)
        self.assertEqual([p[7] for p in self.phases if p[0] == "bursts"], ["wfi"] * 3)
        self.assertEqual(self.run.idle_writes, [
            "cpu0/state1=1,cpu1/state1=1,cpu2/state1=1,cpu3/state1=1",
            "cpu0/state1=0,cpu1/state1=0,cpu2/state1=0,cpu3/state1=0"])
        self.assertFalse(any(info["disable"] for states in self.run.cpuidle.values()
                             for info in states.values()))
        events = lt.read_events(self.run.dir)
        self.assertEqual(events[0]["idle"], "wfi")
        self.assertEqual([e["kind"] for e in events if e["kind"].startswith("idle-")],
                         ["idle-set", "idle-restored"])
        self.phases.clear()
        self.assertEqual(lt.main(["run", "--phase", "cpu"]), 0)
        self.assertIsNone(self.phases[0][7])
        sys.stderr, old = open(self.dir / "stderr", "w"), sys.stderr
        try:
            with self.assertRaises(SystemExit):
                lt.main(["run", "--idle", "deep"])
        finally:
            sys.stderr.close()
            sys.stderr = old

    def test_repeat_passes_idle_cpus_on(self):
        self.assertEqual(lt.main(["repeat", "--times", "2", "--phase", "bursts", "--uptime",
                                  "120", "--idle", "wfi", "--idle-cpus", "0-1"]), 0)
        self.assertEqual(self.run.idle_writes, ["cpu0/state1=1,cpu1/state1=1",
                                                "cpu0/state1=0,cpu1/state1=0"])
        events = lt.read_events(self.run.dir)
        self.assertEqual(events[0]["idle_cpus"], "0-1")
        self.assertIn("repeat, 2 runs, --uptime 120 --idle wfi --idle-cpus 0-1:\n",
                      lt.summary(self.run.dir))
        sys.stderr, old = open(self.dir / "stderr", "w"), sys.stderr
        try:
            self.assertEqual(lt.main(["run", "--phase", "cpu", "--idle-cpus", "0-1"]), 1)
            with self.assertRaises(SystemExit):
                lt.main(["run", "--idle", "wfi", "--idle-cpus", "x"])
        finally:
            sys.stderr.close()
            sys.stderr = old
        self.assertIn("--idle-cpus needs --idle wfi", (self.dir / "stderr").read_text())

    def test_repeat_passes_latency_on(self):
        self.assertEqual(lt.main(["repeat", "--times", "2", "--phase", "bursts", "--uptime",
                                  "120", "--latency", "5000"]), 0)
        self.assertEqual(len(self.run.holders), 1)
        self.assertTrue(self.run.holders[0].killed)
        events = lt.read_events(self.run.dir)
        self.assertEqual(events[0]["latency"], 5000)
        self.assertEqual([e["kind"] for e in events if e["kind"].startswith("latency")],
                         ["latency-set", "latency-released"])
        text = lt.summary(self.run.dir)
        self.assertIn("CPU latency limit (--latency 5000): held, reads 5000 us\n", text)
        self.assertIn("repeat, 2 runs, --uptime 120 --latency 5000:\n", text)

    def test_run_waits_once(self):
        self.assertEqual(lt.main(["run", "--phase", "cpu", "--phase", "bursts", "--uptime",
                                  "3600"]), 0)
        self.assertEqual([p[:3] for p in self.phases], [
            ("wait", 3600, "cpu"), ("cpu", 1800, "cpu"), ("bursts", 1800, "bursts")])
        self.phases.clear()
        self.assertEqual(lt.main(["run", "--phase", "cpu"]), 0)
        self.assertEqual([p[0] for p in self.phases], ["cpu"])

    def test_freq_min_and_idle_phase(self):
        self.assertEqual(lt.main(["run", "--phase", "idle", "--minutes", "10", "--freq",
                                  "min"]), 0)
        self.assertEqual(self.phases[0][:5], ("idle", 600, "idle", "min", "min"))
        self.assertEqual(self.run.freq_writes[0], "policy0=355200:355200,"
                                                  "policy6=355200:355200,"
                                                  "policy12=355200:355200")
        self.assertEqual(self.run.freq_writes[-1], "policy0=355200:3417600,"
                                                   "policy6=355200:4032000,"
                                                   "policy12=355200:4032000")
        self.phases.clear()
        self.assertEqual(lt.main(["run"]), 0)       # all phases but idle
        self.assertEqual([p[0] for p in self.phases], ["cpu", "bursts", "gpu", "cpu+gpu"])

    def test_run_sets_netconsole_and_restores_the_level(self):
        self.assertEqual(lt.main(["run", "--phase", "bursts"]), 0)
        self.assertEqual(self.run.netconsole_calls, [("on", "10.42.0.1", "6666", "8"),
                                                     ("off", "4")])
        self.assertEqual(self.run.printk, 4)
        events = lt.read_events(self.run.dir)
        on = next(e for e in events if e["kind"] == "netconsole-set")
        self.assertEqual((on["why"], on["ok"], on["level"], on["level_before"]),
                         ("start", True, 8, 4))
        self.assertEqual(events[-1]["kind"], "netconsole-off")
        self.assertIsNone(self.run.receiver)
        self.assertIn("netconsole: enx020000000002 10.42.0.2 -> 10.42.0.1:6666, console log "
                      "level 8 (was 4)\n", lt.summary(self.run.dir))

    def test_netconsole_failure_stops_the_start(self):
        old = FakeRun.netconsole_script
        self.addCleanup(setattr, FakeRun, "netconsole_script", old)
        FakeRun.netconsole_script = lambda run, *args: {"boot": BOOT_A, "level_before": 4,
                                                        "error": "no ARP entry for 10.42.0.1"}
        sys.stderr, err = open(self.dir / "stderr", "w"), sys.stderr
        try:
            self.assertEqual(lt.main(["run", "--phase", "bursts"]), 1)
        finally:
            sys.stderr.close()
            sys.stderr = err
        self.assertEqual(self.phases, [])
        self.assertIn("netconsole: not set: no ARP entry for 10.42.0.1",
                      lt.summary(self.run.dir))

    def test_bad_combinations(self):
        sys.stderr, old = open(self.dir / "stderr", "w"), sys.stderr
        try:
            self.assertEqual(lt.main(["run", "--freq", "max", "--cap", "2200000"]), 1)
            self.assertEqual(lt.main(["sweep", "--phase", "bursts", "--phase", "cpu",
                                      "--minutes", "1", "--floor", "max"]), 1)
            self.assertEqual(lt.main(["sweep", "--phase", "bursts", "--minutes", "1",
                                      "--floor", "max,max"]), 1)
            self.assertEqual(lt.main(["repeat", "--times", "0", "--phase", "bursts"]), 1)
        finally:
            sys.stderr.close()
            sys.stderr = old
        self.assertEqual(self.phases, [])


class Summary(Folder):
    def write_run(self):
        run = lt.Run(self.dir, "tester")
        run.event("start", phases=["cpu", "bursts", "gpu"], minutes=30, note="bench on its own "
                  "supply", kernel="7.4.0-test", boot_id=BOOT_A)
        run.phase = "cpu"
        for mhz, temp, volts, power in ((3000, 60, 13.2, 10), (3417.6, 81.5, 12.9, -30.5),
                                        (3200, 75, 13.0, 20)):
            run.take_sample(sample(mhz=mhz, temp=temp, volts=volts, power=power))
        run.phase = "cpu idle"
        run.take_sample(sample(mhz=500, temp=95, volts=12.0, power=50))
        run.phase = "bursts"
        for i in range(12):
            run.take_sample(sample(mhz=1000 + i, ac=1))
        run.kernel.write(f"2026-11-30T19:00:00Z === dmesg boot_id={BOOT_A}\n")
        for i in range(60):
            run.kernel.write(f"2026-11-30T19:00:01Z [{i}.0] line a{i}\n")
        run.kernel.write(f"2026-11-30T19:10:00Z === dmesg boot_id={BOOT_B}\n")
        run.kernel.write("2026-11-30T19:10:00Z [0.0] Booting Linux\n")
        run.kernel.flush()
        run.event("reset", phase="bursts", last_sample=run.last_time, boot_before=BOOT_A,
                  boot_after=BOOT_B, ssh_back_after_s=95)
        run.event("pmic", phase="bursts", **lt.decode_pmic(
            {"boot": BOOT_B, "raw": pon_raw(POWER_KEY_BOOT + UVLO_OFF + POWER_KEY_BOOT)}))
        run.phase = "bursts idle"
        run.take_sample(sample(boot=BOOT_B, mhz=800))
        run.event("phase-skipped", phase="gpu", reason="no Vulkan GPU device (vkmark -L)")
        run.close()
        return run

    def test_per_phase_numbers(self):
        self.write_run()
        text = lt.summary(self.dir)
        cpu = text.split("cpu: CPU sustained")[1].split("bursts: CPU bursts")[0]
        self.assertIn("3 samples", cpu)
        self.assertIn("policy0 3418 MHz", cpu)
        self.assertIn("cpu 81.5 C", cpu)
        self.assertIn("lowest battery voltage: 12.900 V", cpu)
        self.assertIn("highest battery power: -30.5 W", cpu)
        self.assertIn("highest load average: 17.5\n", cpu)
        self.assertIn("no reset", cpu)
        self.assertIn("note: bench on its own supply", text)
        self.assertIn("gpu: GPU\n  skipped: no Vulkan GPU device", text)
        self.assertTrue(text.endswith("1 reset\n"))

    def test_reset_section(self):
        self.write_run()
        text = lt.summary(self.dir)
        bursts = text.split("bursts: CPU bursts")[1].split("gpu: GPU")[0]
        self.assertIn(f"RESET in bursts", bursts)
        self.assertIn(f"{BOOT_A} -> {BOOT_B}, SSH back after 95 s", bursts)
        samples = bursts.split("last 10 samples:\n")[1].split("  last 50 kernel")[0]
        rows = list(csv.reader(line.strip() for line in samples.splitlines()))
        self.assertEqual(rows[0][:3], ["time", "phase", "boot_id"])
        self.assertEqual(len(rows), 11)
        self.assertTrue(all(r[2] == BOOT_A for r in rows[1:]))
        self.assertEqual(rows[-1][rows[0].index("freq_policy0_mhz")], "1011")
        kernel = bursts.split("last 50 kernel log lines:\n")[1].split("  PMIC")[0].splitlines()
        kernel = [k for k in kernel if k.startswith("    ")]
        self.assertEqual(len(kernel), 50)
        self.assertTrue(kernel[0].endswith("line a10"))
        self.assertTrue(kernel[-1].endswith("line a59"))
        self.assertNotIn("Booting Linux", bursts)
        pmic = bursts.split("  PMIC, last power-off or reset (read ")[1].splitlines()
        self.assertEqual(pmic[1:5], [
            "    reset trigger: PS_HOLD (PS_HOLD/MSM controlled shutdown) [0x0084]",
            "    reset type: SHUTDOWN",
            "    faults: FAULT_REASON1 UVLO (undervoltage lockout); FAULT_REASON2 RESTART_PON",
            "    power-on trigger: KPDPWR_N (power key) [0x0087]"])

    def test_reset_with_no_pmic_reading(self):
        run = lt.Run(self.dir, "tester")
        run.event("start", phases=["cpu"], minutes=1, kernel="k", boot_id=BOOT_A)
        run.phase = "cpu"
        run.take_sample(sample())
        run.close()
        run.event("reset", phase="cpu", last_sample=run.last_time, boot_before=BOOT_A,
                  boot_after=BOOT_B, ssh_back_after_s=40)
        run.event("pmic", phase="cpu", boot=BOOT_B, error="no regmap")
        self.assertIn("  PMIC: not read: no regmap\n", lt.summary(self.dir))

    def test_report_command_prints_the_summary(self):
        self.write_run()
        from io import StringIO
        out, old = StringIO(), sys.stdout
        sys.stdout = out
        try:
            self.assertEqual(lt.main(["report", str(self.dir)]), 0)
        finally:
            sys.stdout = old
        self.assertEqual(out.getvalue(), lt.summary(self.dir))

    def test_no_answer(self):
        run = lt.Run(self.dir, "tester")
        run.event("start", phases=["gpu", "cpu+gpu"], minutes=30, kernel="k", boot_id=BOOT_A)
        run.phase = "gpu"
        for i in range(3):
            run.take_sample(sample(mhz=2000 + i))
        run.kernel.write(f"2026-11-30T19:00:00Z === dmesg boot_id={BOOT_A}\n")
        run.kernel.write("2026-11-30T19:00:01Z [1.0] last words\n")
        run.close()
        run.event("streams-stopped", phase="gpu", last_sample=run.last_time, boot_id=BOOT_A)
        run.event("no-answer", phase="gpu", waited_s=300)
        text = lt.summary(self.dir)
        gpu = text.split("gpu: GPU")[1].split("cpu+gpu:")[0]
        self.assertIn(f"NO ANSWER in gpu: last sample {run.last_time}, boot ID {BOOT_A}, no SSH "
                      f"within 300 s", gpu)
        self.assertIn("last words", gpu)
        self.assertIn(",2002", gpu)
        self.assertNotIn("no reset", gpu)
        self.assertTrue(text.endswith("no SSH answer after 1 stop\n"))

    def test_fixed_frequency(self):
        run = FakeRun(self.dir, [BOOT_A])
        run.floor_spec = run.cap_spec = 3300000
        run.event("start", phases=["cpu", "bursts"], minutes=30, kernel="7.4.0-rc5-test",
                  boot_id=BOOT_A, floor=3300000, cap=3300000)
        run.fix_freq("start")
        run.phase = "cpu"
        for mhz in [3225.6] * 3 + [902.4, 355.2, 3225.6] + [2208.0, 3225.6] * 11:
            run.take_sample(sample(mhz=mhz, mhz6=3225.6, mhz12=3225.6))
        run.phase = "bursts"
        run.take_sample(sample(mhz=3225.6, mhz6=3225.6, mhz12=3225.6))
        run.kernel.write(f"2026-11-30T19:00:00Z === dmesg boot_id={BOOT_A}\n")
        run.kernel.flush()
        run.event("reset", phase="bursts", last_sample=run.last_time, boot_before=BOOT_A,
                  boot_after=BOOT_B, ssh_back_after_s=30)
        run.event("kernel", phase="bursts", release="7.4.0-rc5-test", boot_id=BOOT_B)
        run.event("pmic", phase="bursts", boot=BOOT_B, error="no regmap")
        run.reboot()
        run.fix_freq("reset")
        run.restore_freq()
        run.close()
        text = lt.summary(self.dir)
        self.assertIn("kernel 7.4.0-rc5-test, phases cpu, bursts", text)
        self.assertIn("CPU clock limits (--floor 3300000 --cap 3300000): policy0 fixed 3225.6 "
                      "MHz, policy6 fixed 3225.6 MHz, policy12 fixed 3225.6 MHz\n", text)
        self.assertIn("  limits before the run (min-max): policy0 355.2-3417.6 MHz", text)
        self.assertIn("  limits restored at the end\n", text)
        cpu = text.split("cpu: CPU sustained")[1].split("bursts: CPU bursts")[0]
        self.assertIn("  left the limits: policy0 12 times, lowest 355 MHz\n", cpu)
        listed = [line for line in cpu.splitlines() if line.startswith("    20")]
        self.assertEqual(len(listed), 10)
        self.assertRegex(listed[0], r"policy0 at 902 MHz \(fixed 3225.6 MHz\), back after \d+ s, "
                                    r"lowest 355 MHz$")
        self.assertIn("    and 2 more in events.log", cpu)
        self.assertTrue(cpu.rstrip().endswith("no reset"))
        bursts = text.split("bursts: CPU bursts")[1]
        self.assertNotIn("left the limits", bursts)
        self.assertIn("  kernel after the reset: 7.4.0-rc5-test\n", bursts)
        self.assertIn("  clock limits written again: ok\n", bursts)

    def test_runs_from_before_floor_and_cap(self):
        fixed = {"policy0": 3417600, "policy6": 4032000}
        before = {"policy0": [355200, 3417600], "policy6": [355200, 4032000]}
        run = lt.Run(self.dir, "tester")
        run.event("start", phases=["cpu"], minutes=30, kernel="k", boot_id=BOOT_A, freq="max")
        run.event("freq-set", phase="start", why="start", freq="max", fixed_khz=fixed,
                  before_khz=before, now_khz=before, ok=True)
        run.phase = "cpu"
        run.take_sample(sample(mhz=2630.4))
        run.event("freq-left", phase="cpu", policy="policy0", n=1, at=run.last_time, mhz=2630.4,
                  fixed_mhz=3417.6)
        run.event("freq-restored", restored_khz=before, now_khz=before, ok=True)
        run.close()
        text = lt.summary(self.dir)
        self.assertIn("CPU clock limits (--freq max): policy0 fixed 3417.6 MHz, policy6 fixed "
                      "4032.0 MHz\n", text)
        self.assertIn("policy0 at 2630 MHz (fixed 3418 MHz), not back in this phase", text)

    def test_sweep(self):
        run = FakeRun(self.dir, [BOOT_A])
        floors = [355200, 1000000, 2208000, "max"]
        labels = [f"bursts floor {f}" for f in floors]
        run.event("start", phases=labels, minutes=10, kernel="7.4.0-test", boot_id=BOOT_A,
                  floor=355200, cap=2208000, sweep="bursts", floors=floors)
        run.floor_spec, run.cap_spec = 355200, 2208000
        run.fix_freq("start")
        run.kernel.write(f"2026-11-30T19:00:00Z === dmesg boot_id={BOOT_A}\n")
        run.kernel.flush()
        for n, (label, floor) in enumerate(zip(labels[:3], floors)):
            if n:
                run.floor_spec = floor
                run.fix_freq("step")
            run.phase = label
            started = f"2026-11-30T19:{n}0:00Z"
            with open(self.dir / "events.log", "a") as events:
                events.write(f'{started} phase-start {{"phase": "{label}", "seconds": 600}}\n')
            run.take_sample(sample(mhz=2208.0, mhz6=2188.8, mhz12=2188.8))
            if n == 0:
                run.event("reset", phase=label, last_sample="2026-11-30T19:00:13Z",
                          boot_before=BOOT_A, boot_after=BOOT_B, ssh_back_after_s=30)
                run.event("reset", phase=label + " idle", last_sample="2026-11-30T19:11:00Z",
                          boot_before=BOOT_B, boot_after=BOOT_A, ssh_back_after_s=30)
            if n == 1:
                run.event("streams-stopped", phase=label + " idle",
                          last_sample="2026-11-30T19:10:42Z", boot_id=BOOT_A)
                run.event("reset", phase=label + " idle", last_sample="2026-11-30T19:10:42Z",
                          boot_before=BOOT_A, boot_after=BOOT_B, ssh_back_after_s=30)
        run.restore_freq()
        run.close()
        text = lt.summary(self.dir)
        self.assertIn("CPU clock limits (--floor 355200,1000000,2208000,max --cap 2208000): "
                      "per step below\n", text)
        self.assertIn("bursts floor 1000000: CPU bursts, floor 1000000\n  limits: policy0 "
                      "floor 902.4 MHz, cap 2208.0 MHz, policy6 floor 883.2 MHz, cap 2188.8 MHz",
                      text)
        self.assertIn("bursts floor 2208000: CPU bursts, floor 2208000\n  limits: policy0 "
                      "fixed 2208.0 MHz", text)
        self.assertIn("bursts floor max: CPU bursts, floor max\n  not run\n", text)
        sweep = text.split("sweep of bursts, cap 2208000:\n")[1]
        self.assertEqual(sweep.splitlines()[:6], [
            "  floor 355200: 2 resets, first 13 s after the step started",
            "  floor 1000000: 1 reset, first 42 s after the step started in the idle",
            "  floor 2208000: no reset",
            "  floor max: not run",
            "lowest floor with no reset: 2208000",
            ""])

    def test_repeat(self):
        run = lt.Run(self.dir, "tester")
        labels = ["bursts run 1", "bursts run 2", "bursts run 3"]
        run.event("start", phases=labels, minutes=30, kernel="k", boot_id=BOOT_A, cap=2200000,
                  uptime=120, repeat=3)
        run.close()
        with open(self.dir / "events.log", "a") as events:
            for line in (
                    '2026-12-01T10:00:00Z reboot-asked {"phase": "bursts run 1 wait", '
                    '"uptime_s": 4000.0, "wanted_s": 120}',
                    '2026-12-01T10:00:40Z reboot {"phase": "bursts run 1 wait", "last_sample": '
                    '"2026-12-01T10:00:05Z", "uptime_s": 4005.0, "boot_before": "a", '
                    '"boot_after": "b", "ssh_back_after_s": 35}',
                    '2026-12-01T10:02:00Z phase-start {"phase": "bursts run 1", "seconds": 1800, '
                    '"uptime_s": 121.4}',
                    '2026-12-01T10:02:15Z reset {"phase": "bursts run 1", "last_sample": '
                    '"2026-12-01T10:02:13Z", "uptime_s": 134.0, "boot_before": "b", '
                    '"boot_after": "c", "ssh_back_after_s": 30}',
                    '2026-12-01T10:03:30Z reset {"phase": "bursts run 2 wait", "last_sample": '
                    '"2026-12-01T10:03:20Z", "uptime_s": 52.0, "boot_before": "c", '
                    '"boot_after": "d", "ssh_back_after_s": 30}',
                    '2026-12-01T10:05:00Z phase-start {"phase": "bursts run 2", "seconds": 1800, '
                    '"uptime_s": 120.2}',
                    '2026-12-01T10:37:00Z phase-start {"phase": "bursts run 3", "seconds": 1800, '
                    '"uptime_s": 123.0}',
                    '2026-12-01T10:38:40Z reset {"phase": "bursts run 3", "last_sample": '
                    '"2026-12-01T10:38:30Z", "uptime_s": 213.0, "boot_before": "e", '
                    '"boot_after": "f", "ssh_back_after_s": 30}',
                    '2026-12-01T10:40:40Z reset {"phase": "bursts run 3 idle", "last_sample": '
                    '"2026-12-01T10:40:30Z", "uptime_s": 95.0, "boot_before": "f", '
                    '"boot_after": "g", "ssh_back_after_s": 30}'):
                events.write(line + "\n")
        text = lt.summary(self.dir)
        repeat = text.split("repeat, 3 runs, --cap 2200000 --uptime 120:\n")[1].splitlines()
        self.assertEqual(repeat[:5], [
            "  run 1: started at uptime 121 s; reset 13 s after the start (uptime 134 s); "
            "1 reset in 13 s of bursts: one per 13 s",
            "  run 2: started at uptime 120 s; no reset; no reset in 1800 s of bursts",
            "  run 3: started at uptime 123 s; reset 90 s after the start (uptime 213 s); reset "
            "210 s after the start in the idle (uptime 95 s); 1 reset in 90 s of bursts: one "
            "per 90 s",
            "2 of 3 runs reset; median time to the first reset 52 s; uptime at each reset: "
            "134 s, 213 s, 95 s",
            "resets while waiting for the uptime: 1 (uptime 52 s)"])
        run1 = text.split("bursts run 1: CPU bursts, run 1\n")[1].split("bursts run 2:")[0]
        self.assertIn("  started at uptime 121 s\n", run1)
        self.assertIn("  rebooted for --uptime at 2026-12-01T10:00:40Z (uptime 4005 s), SSH back "
                      "after 35 s\n", run1)
        self.assertIn("RESET in bursts run 1: last sample 2026-12-01T10:02:13Z at uptime 134 s, "
                      "boot ID b -> c", run1)
        run2 = text.split("bursts run 2: CPU bursts, run 2\n")[1].split("bursts run 3:")[0]
        self.assertIn("RESET in bursts run 2 wait", run2)
        self.assertNotIn("no reset", run2)

    def test_idle_wfi(self):
        run = FakeRun(self.dir, [BOOT_A])
        labels = ["bursts run 1", "bursts run 2"]
        run.event("start", phases=labels, minutes=30, kernel="k", boot_id=BOOT_A, uptime=120,
                  idle="wfi", repeat=2)
        run.cpuidle["cpu2"]["state1"]["disable"] = 1
        run.idle_spec = "wfi"
        run.fix_idle("start")
        run.kernel.write(f"2026-12-01T10:00:00Z === dmesg boot_id={BOOT_A}\n")
        run.kernel.flush()
        run.phase = labels[0]
        run.read_idle_usage()                           # each read: 40 WFI entries
        run.event("phase-start", phase=labels[0], seconds=1800, uptime_s=121.0)
        run.take_sample(sample())
        run.event("reset", phase=labels[0], last_sample=run.last_time, uptime_s=134.0,
                  boot_before=BOOT_A, boot_after=BOOT_B, ssh_back_after_s=30)
        run.reboot()
        run.fix_idle("reset")
        run.phase = labels[0] + " idle"
        run.read_idle_usage()
        run.phase = labels[1]
        run.read_idle_usage()
        run.event("phase-start", phase=labels[1], seconds=1800, uptime_s=120.0)
        run.cpuidle["cpu0"]["state1"]["usage"] = 3      # a CPU in a disabled state
        run.phase = labels[1] + " idle"
        run.read_idle_usage()
        run.restore_idle()
        run.close()
        text = lt.summary(self.dir)
        self.assertIn("CPU idle states (--idle wfi): disabled state1 cpu-sleep-0 on 4 CPUs\n"
                      "  CPU groups: policy0 (CPUs 0-1) WFI only, policy2 (CPUs 2-3) WFI only\n"
                      "  idle states disabled before the run: cpu2 state1\n"
                      "  idle states restored at the end\n", text)
        run1 = text.split("bursts run 1: CPU bursts, run 1\n")[1].split("bursts run 2:")[0]
        self.assertIn("  idle state entries, all CPUs: state0 WFI 40, state1 cpu-sleep-0 "
                      "(disabled) 0; not counted before a reset\n", run1)
        self.assertIn("  idle states written again: ok\n", run1)
        run2 = text.split("bursts run 2: CPU bursts, run 2\n")[1]
        self.assertIn("  idle state entries, all CPUs: state0 WFI 40, state1 cpu-sleep-0 "
                      "(disabled) 3\n"
                      "  idle state entries, policy0 (CPUs 0-1): state0 WFI 20, state1 "
                      "cpu-sleep-0 (disabled) 3\n"
                      "  idle state entries, policy2 (CPUs 2-3): state0 WFI 20, state1 "
                      "cpu-sleep-0 (disabled) 0\n", run2)
        self.assertIn("repeat, 2 runs, --uptime 120 --idle wfi:\n", text)

    def test_idle_cpus_groups(self):
        run = FakeRun(self.dir, [BOOT_A])
        run.event("start", phases=["bursts"], minutes=30, kernel="k", boot_id=BOOT_A,
                  idle="wfi", idle_cpus="1-3")
        run.idle_spec, run.idle_cpus = "wfi", [1, 2, 3]
        run.fix_idle("start")
        run.phase = "bursts"
        run.read_idle_usage()
        run.phase = "bursts idle"
        run.read_idle_usage()
        run.restore_idle()
        run.close()
        text = lt.summary(self.dir)
        self.assertIn("CPU idle states (--idle wfi): disabled state1 cpu-sleep-0 on 3 CPUs "
                      "(--idle-cpus 1-3)\n"
                      "  CPU groups: policy0 (CPUs 0-1) WFI only on 1 of 2 CPUs, "
                      "policy2 (CPUs 2-3) WFI only\n", text)
        self.assertIn("  idle state entries, all CPUs: state0 WFI 40, state1 cpu-sleep-0 "
                      "(disabled) 10\n"
                      "  idle state entries, policy0 (CPUs 0-1): state0 WFI 20, state1 "
                      "cpu-sleep-0 (disabled) 10\n"
                      "  idle state entries, policy2 (CPUs 2-3): state0 WFI 20, state1 "
                      "cpu-sleep-0 (disabled) 0\n", text)
        run = FakeRun(self.dir / "two", [BOOT_A])
        run.event("start", phases=["bursts"], minutes=30, kernel="k", boot_id=BOOT_A,
                  idle="wfi", idle_cpus="2-3")
        run.idle_spec, run.idle_cpus = "wfi", [2, 3]
        run.fix_idle("start")
        run.close()
        self.assertIn("  CPU groups: policy0 (CPUs 0-1) idle states as before, "
                      "policy2 (CPUs 2-3) WFI only\n", lt.summary(self.dir / "two"))

    def test_domain_entries_and_bootstatus(self):
        run = FakeRun(self.dir, [BOOT_A])
        run.event("start", phases=["bursts"], minutes=30, kernel="k", boot_id=BOOT_A,
                  latency=5000)
        run.latency_us = 5000
        run.hold_latency("start")
        run.kernel.write(f"2026-12-01T10:00:00Z === dmesg boot_id={BOOT_A}\n")
        run.kernel.flush()
        run.phase = "bursts"
        run.read_domains()
        run.event("phase-start", phase="bursts", seconds=1800, uptime_s=121.0)
        run.read_domains()
        run.take_sample(sample())
        run.event("reset", phase="bursts", last_sample=run.last_time, uptime_s=134.0,
                  boot_before=BOOT_A, boot_after=BOOT_B, ssh_back_after_s=30)
        run.reboot()
        run.watchdog = "0"
        run.read_bootstatus()
        run.hold_latency("reset")
        run.read_domains()
        run.phase = "bursts idle"
        run.read_domains()
        run.release_latency()
        run.close()
        text = lt.summary(self.dir)
        self.assertIn(entries("  domain idle entries (0 s counted): system cluster-ss3 0 (? /s, "
                              "rejected 2), cpu-cluster0 cluster-cl5 10 (? /s, rejected 2), "
                              "cpu-cluster1 cluster-cl5 10 (? /s, rejected 2); not counted "
                              "across a reset\n"), text)
        self.assertIn("  latency limit held again: ok\n"
                      "  watchdog bootstatus: 0 (not the watchdog)\n", text)
        run.event("domain-usage", phase="cpu", error="pm_genpd on the laptop failed")
        self.assertEqual(lt.domain_usage_lines(lt.read_events(self.dir), ("cpu",)), [])

    def test_domain_state_names(self):
        run = FakeRun(self.dir, [BOOT_A])
        run.event("start", phases=["bursts"], minutes=30, kernel="k", boot_id=BOOT_A)
        run.phase = "bursts"
        run.read_domains()
        run.read_domains()
        text = lt.summary(self.dir)
        self.assertIn("domain idle states: system cluster-ss3; cpu-cluster0 cluster-cl5; "
                      "cpu-cluster1 cluster-cl5\n", text)
        self.assertNotIn("DIFFERENT", text)
        cl4 = {"name": "cluster-cl4", "usage": 0, "rejected": 0}
        for n in range(2):
            states = run.genpd[f"power-domain-cpu-cluster{n}"]
            states["S1"] = states["S0"]
            states["S0"] = dict(cl4)
        run.phase = "bursts idle"
        run.read_domains()
        run.close()
        events = lt.read_events(self.dir)
        lines = lt.domain_names_lines(events)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1], f"  DIFFERENT at {events[-1]['time']} (bursts idle): "
                         "system cluster-ss3; cpu-cluster0 cluster-cl4, cluster-cl5; "
                         "cpu-cluster1 cluster-cl4, cluster-cl5")
        run.event("domain-usage", phase="cpu", error="pm_genpd on the laptop failed")
        self.assertEqual(len(lt.domain_names_lines(lt.read_events(self.dir))), 2)
        self.assertEqual(lt.domain_names_lines([]), [])

    def test_idle_not_set(self):
        run = lt.Run(self.dir, "tester")
        run.event("start", phases=["bursts"], minutes=30, kernel="k", boot_id=BOOT_A,
                  idle="wfi")
        run.event("idle-set", phase="start", why="start", error="cpuidle on the laptop failed")
        run.close()
        self.assertIn("CPU idle states (--idle wfi): not set: cpuidle on the laptop failed\n",
                      lt.summary(self.dir))

    def test_no_reset(self):
        run = lt.Run(self.dir, "tester")
        run.event("start", phases=["cpu"], minutes=1, kernel="k", boot_id=BOOT_A)
        run.phase = "cpu"
        run.take_sample(sample())
        run.close()
        text = lt.summary(self.dir)
        self.assertTrue(text.endswith("no reset in the load test\n"))


class FreqMin(unittest.TestCase):
    def test_min_spec(self):
        self.assertEqual(lt.freq_spec("min"), "min")
        self.assertEqual(lt.floor_list("min,1000000,max"), ["min", 1000000, "max"])
        self.assertEqual(lt.fixed_freq("min", cpufreq()["policy0"]), 355200)
        self.assertEqual(lt.fixed_freq("max", cpufreq()["policy6"]), 4032000)
        with self.assertRaises(lt.argparse.ArgumentTypeError):
            lt.freq_spec("lowest")


class IdlePhase(Folder):
    def test_idle_phase_runs_no_load(self):
        out = self.dir / "out"
        old = sys.stdout
        sys.stdout = open(out, "w")
        try:
            self.assertEqual(lt.laptop_load("idle", 0.2, "-"), 0)
        finally:
            sys.stdout.close()
            sys.stdout = old
        self.assertEqual(out.read_text(), "started no load\nfinished\n")
        self.assertEqual(lt.phase_title("idle run 1"), "Idle, run 1")


def write_events(folder, lines):
    """events.log from (time, kind, data) with chosen times."""
    with open(Path(folder) / "events.log", "w") as events:
        for when, kind, data in lines:
            events.write(f"{when} {kind} {json.dumps(data)}\n")


def domains(cl4, ss3=0):
    """A domain reading with cl4 entries on each of two clusters."""
    out = {"power-domain-system": {"S0": {"name": "cluster-ss3", "usage": ss3, "rejected": 0}}}
    for n in range(2):
        out[f"power-domain-cpu-cluster{n}"] = {"S0": {"name": "cluster-cl4", "usage": cl4 * (n + 1),
                                                      "rejected": 1}}
    return out


class DomainRate(Folder):
    def test_entries_per_second_load_and_idle(self):
        write_events(self.dir, [
            ("2026-12-04T10:00:00Z", "start", {"phases": ["bursts"], "minutes": 30,
                                               "kernel": "k", "boot_id": BOOT_A}),
            ("2026-12-04T10:00:00Z", "domain-usage", {"phase": "bursts", "boot": BOOT_A,
                                                      "domains": domains(1000)}),
            ("2026-12-04T10:00:00Z", "phase-start", {"phase": "bursts", "seconds": 1800}),
            ("2026-12-04T10:30:00Z", "phase-end", {"phase": "bursts", "result": "done"}),
            ("2026-12-04T10:30:00Z", "domain-usage", {"phase": "bursts", "boot": BOOT_A,
                                                      "domains": domains(1000 + 1800 * 50),
                                                      "at": "phase-end"}),
            ("2026-12-04T10:32:00Z", "domain-usage", {"phase": "bursts idle", "boot": BOOT_A,
                                                      "domains": domains(91000 + 120 * 200)})])
        lines = lt.domain_usage_lines(lt.read_events(self.dir), ("bursts", "bursts idle"))
        self.assertEqual(lines, [entries(
            "  domain idle entries (1800 s counted): system cluster-ss3 0 (0.0/s, rejected 0), "
            "cpu-cluster0 cluster-cl4 90000 (50/s, rejected 0), cpu-cluster1 cluster-cl4 "
            "180000 (100/s, rejected 0)"), entries(
            "  domain idle entries in the idle after it (120 s counted): system cluster-ss3 0 "
            "(0.0/s, rejected 0), cpu-cluster0 cluster-cl4 24000 (200/s, rejected 0), "
            "cpu-cluster1 cluster-cl4 48000 (400/s, rejected 0)")])

    def test_phase_cut_short_by_a_reset(self):
        write_events(self.dir, [
            ("2026-12-04T10:00:00Z", "domain-usage", {"phase": "bursts", "boot": BOOT_A,
                                                      "domains": domains(0)}),
            ("2026-12-04T10:01:15Z", "streams-stopped", {"phase": "bursts"}),
            ("2026-12-04T10:01:16Z", "domain-usage", {"phase": "bursts", "boot": BOOT_A,
                                                      "domains": domains(9700 * 70),
                                                      "at": "last-reading",
                                                      "read_at": "2026-12-04T10:01:10Z"}),
            ("2026-12-04T10:02:00Z", "reset", {"phase": "bursts"}),
            ("2026-12-04T10:02:05Z", "domain-usage", {"phase": "bursts", "boot": BOOT_B,
                                                      "domains": domains(5000)}),
            ("2026-12-04T10:02:05Z", "domain-usage", {"phase": "bursts", "boot": BOOT_B,
                                                      "domains": domains(5000),
                                                      "at": "phase-end"}),
            ("2026-12-04T10:04:05Z", "domain-usage", {"phase": "bursts idle", "boot": BOOT_B,
                                                      "domains": domains(5000 + 120 * 100)})])
        lines = lt.domain_usage_lines(lt.read_events(self.dir), ("bursts", "bursts idle"))
        self.assertEqual(lines[0], entries(
            "  domain idle entries (70 s counted): system cluster-ss3 0 "
            "(0.0/s, rejected 0), cpu-cluster0 cluster-cl4 679000 (9700/s, "
            "rejected 0), cpu-cluster1 cluster-cl4 1358000 (19400/s, rejected 0); "
            "not counted across a reset"))
        self.assertIn(entries("cpu-cluster0 cluster-cl4 12000 (100/s, rejected 0)"), lines[1])

    def test_runs_without_a_phase_end_reading_get_one_line(self):
        write_events(self.dir, [
            ("2026-12-04T10:00:00Z", "domain-usage", {"phase": "bursts", "boot": BOOT_A,
                                                      "domains": domains(0)}),
            ("2026-12-04T10:32:00Z", "domain-usage", {"phase": "bursts idle", "boot": BOOT_A,
                                                      "domains": domains(1920 * 10)})])
        self.assertEqual(lt.domain_usage_lines(lt.read_events(self.dir),
                                               ("bursts", "bursts idle")),
                         [entries("  domain idle entries (1920 s counted): system cluster-ss3 0 "
                                  "(0.0/s, rejected 0), cpu-cluster0 cluster-cl4 19200 (10/s, "
                                  "rejected 0), cpu-cluster1 cluster-cl4 38400 (20/s, "
                                  "rejected 0)")])


def quick_watch(test):
    """Short stalls and sleeps for watch() in a test."""
    old = lt.STALL, lt.WAIT_SSH, lt.time.sleep
    lt.STALL, lt.WAIT_SSH = 0.2, 1
    lt.time.sleep = lambda s: old[2](min(s, 0.05))
    test.addCleanup(lambda: setattr(lt, "STALL", old[0]) or setattr(lt, "WAIT_SSH", old[1])
                    or setattr(lt.time, "sleep", old[2]))


class DomainStream(Folder):
    def setUp(self):
        super().setUp()
        quick_watch(self)

    def feed(self, run, boot, count):
        for _ in range(count):
            run.take_sample(sample(boot=boot))

    def test_last_reading_before_a_reset_is_recorded(self):
        run = self.run_of(FakeRun(self.dir, [None, BOOT_B]))
        run.phase = "bursts"
        run.read_domains()
        self.feed(run, BOOT_A, 2)
        stream = {"boot": BOOT_A, "domains": domains(700)}
        run.domain_last = ("2026-12-04T10:01:10Z", time.monotonic(), stream)
        run.reboot()
        self.assertEqual(run.watch(time.monotonic() + 5, tick=0.05), "reset")
        events = lt.read_events(self.dir)
        self.assertEqual([e["kind"] for e in events], [
            "domain-usage", "streams-stopped", "domain-usage", "reset", "kernel", "pmic",
            "watchdog", "cmdline", "domain-usage"])
        last = events[2]
        self.assertEqual((last["phase"], last["boot"], last["at"], last["read_at"]),
                         ("bursts", BOOT_A, "last-reading", "2026-12-04T10:01:10Z"))
        self.assertEqual(last["domains"], stream["domains"])

    def test_older_or_other_boot_readings_are_not_recorded(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.phase = "bursts"
        run.domain_last = ("2026-12-04T10:01:10Z", time.monotonic(),
                           {"boot": BOOT_A, "domains": domains(1)})
        run.read_domains()                  # newer than the stream's reading
        run.last_domains("bursts", BOOT_A)
        run.domain_last = ("2026-12-04T10:01:20Z", time.monotonic(),
                           {"boot": BOOT_B, "domains": domains(1)})
        run.last_domains("bursts", BOOT_A)
        self.assertEqual([e.get("at") for e in lt.read_events(self.dir)], [None])

    def test_genpd_stream_prints_until_the_pipe_breaks(self):
        printed = []
        old_read, old_sleep = lt.laptop_genpd_read, lt.time.sleep
        self.addCleanup(setattr, lt, "laptop_genpd_read", old_read)
        lt.laptop_genpd_read = lambda: {"boot": BOOT_A, "domains": {}}

        def sleep(seconds):
            printed.append(seconds)
            if len(printed) == 3:
                raise BrokenPipeError
        lt.time.sleep = sleep
        sys.stdout, out = open(self.dir / "out", "w"), sys.stdout
        try:
            self.assertEqual(lt.laptop_genpd(["10"]), 0)
        finally:
            sys.stdout.close()
            sys.stdout = out
            lt.time.sleep = old_sleep
        self.assertEqual(printed, [10.0, 10.0, 10.0])
        self.assertEqual(len((self.dir / "out").read_text().splitlines()), 3)


ARP_TABLE = """IP address       HW type     Flags       HW address            Mask     Device
10.0.0.1         0x1         0x2         52:54:00:00:00:01     *        wlan0
10.42.0.1        0x1         0x2         02:00:00:00:00:01     *        enx020000000002
10.42.0.9        0x1         0x0         00:00:00:00:00:00     *        enx020000000002
"""


class Netconsole(Folder):
    def test_configfs_settings(self):
        self.assertEqual(lt.netconsole_settings("enx020000000002", "10.42.0.2", "10.42.0.1",
                                                "02:00:00:00:00:01", 6666), [
            ("dev_name", "enx020000000002"), ("local_ip", "10.42.0.2"),
            ("remote_ip", "10.42.0.1"), ("remote_mac", "02:00:00:00:00:01"),
            ("remote_port", "6666")])
        self.assertNotIn("remote_mac", dict(lt.netconsole_settings("usb0", "a", "b", None, 1)))
        self.assertEqual(lt.arp_entry(ARP_TABLE, "10.42.0.1"),
                         ("enx020000000002", "02:00:00:00:00:01"))
        self.assertIsNone(lt.arp_entry(ARP_TABLE, "10.42.0.9"))     # incomplete entry
        self.assertIsNone(lt.arp_entry(ARP_TABLE, "10.42.0.7"))

    def laptop(self, *argv):
        sys.stdout, out = open(self.dir / "out", "w"), sys.stdout
        try:
            self.assertEqual(lt.laptop_netconsole(list(argv)), 0)
        finally:
            sys.stdout.close()
            sys.stdout = out
        return json.loads((self.dir / "out").read_text())

    def test_laptop_sets_and_removes_the_target(self):
        root, printk, arp, kmsg = (self.dir / "netconsole", self.dir / "printk",
                                   self.dir / "arp", self.dir / "kmsg")
        root.mkdir()
        printk.write_text("4\t4\t1\t7\n")
        arp.write_text(ARP_TABLE.replace("10.42.0.1 ", "127.0.0.1 "))
        modprobe = []
        for name, value in (("NETCONSOLE", root), ("PRINTK", printk), ("ARP", arp),
                            ("KMSG", kmsg)):
            self.addCleanup(setattr, lt, name, getattr(lt, name))
            setattr(lt, name, value)
        self.addCleanup(setattr, lt.subprocess, "run", lt.subprocess.run)
        lt.subprocess.run = lambda argv, **k: modprobe.append(argv) or type(
            "Done", (), {"returncode": 0, "stdout": ""})()
        reading = self.laptop("on", "127.0.0.1", "6666", "8")
        self.assertNotIn("error", reading)
        self.assertEqual(modprobe, [["modprobe", "netconsole"]])
        target = root / "load"
        self.assertEqual({f.name: f.read_text() for f in target.iterdir()}, {
            "dev_name": "enx020000000002", "local_ip": "127.0.0.1", "remote_ip": "127.0.0.1",
            "remote_mac": "02:00:00:00:00:01", "remote_port": "6666", "enabled": "1"})
        self.assertEqual((reading["level_before"], reading["level"], reading["enabled"]),
                         (4, 8, True))
        self.assertEqual(kmsg.read_text(), "load-test: netconsole to 127.0.0.1:6666\n")
        self.assertEqual(printk.read_text(), "8")
        for f in target.iterdir():          # configfs removes the attributes with the folder
            f.unlink()
        reading = self.laptop("off", "4")
        self.assertEqual((reading["level_before"], reading["level"]), (8, 4))
        self.assertFalse(target.exists())
        arp.write_text("")
        self.assertEqual(self.laptop("on", "127.0.0.1", "6666", "8")["error"],
                         "no ARP entry for 127.0.0.1")

    def test_reset_sets_netconsole_again(self):
        quick_watch(self)
        run = self.run_of(FakeRun(self.dir, [None, BOOT_B]))
        run.start_receiver()
        run.netconsole_on("start", BOOT_A)
        run.phase = "bursts"
        run.take_sample(sample())
        run.reboot()
        self.assertEqual(run.watch(time.monotonic() + 5, tick=0.05), "reset")
        run.netconsole_off()
        events = lt.read_events(self.dir)
        self.assertEqual([e["kind"] for e in events], [
            "netconsole-set", "streams-stopped", "reset", "kernel", "pmic", "watchdog", "cmdline",
            "netconsole-set", "domain-usage", "netconsole-off"])
        self.assertEqual((events[7]["why"], events[7]["ok"]), ("reset", True))
        self.assertEqual(run.netconsole_calls[-1], ("off", "4"))
        self.assertEqual([line.split(" ", 1)[1] for line in
                          (self.dir / "netconsole.log").read_text().splitlines()],
                         [f"=== netconsole boot_id={BOOT_A}", f"=== netconsole boot_id={BOOT_B}"])

    def test_datagrams_become_lines(self):
        out = self.dir / "net.log"
        with open(out, "w") as file:
            log = lt.NetconsoleLog(file)
            self.assertEqual(log.feed(b"[  1.0] one\n[  1.1] tw", "T1"), ["[  1.0] one"])
            self.assertEqual(log.feed(b"o\n", "T2"), ["[  1.1] two"])
            log.feed(b"[  1.2] three", "T3")
            log.flush()
            log.feed(b"", "T4")
        self.assertEqual(out.read_text(), "T1 [  1.0] one\nT1 [  1.1] two\nT3 [  1.2] three\n")

    def test_receiver_writes_what_arrives(self):
        run = self.run_of(lt.Run(self.dir, "tester"))
        old = lt.LAPTOP
        self.addCleanup(setattr, lt, "LAPTOP", old)
        lt.LAPTOP = "127.0.0.1"
        port = lt.NETCONSOLE_PORT
        self.addCleanup(setattr, lt, "NETCONSOLE_PORT", port)
        probe = lt.socket.socket(lt.socket.AF_INET, lt.socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        lt.NETCONSOLE_PORT = probe.getsockname()[1]
        probe.close()
        run.start_receiver()
        sender = lt.socket.socket(lt.socket.AF_INET, lt.socket.SOCK_DGRAM)
        crashes = []
        run.kernel_line = crashes.append
        sender.sendto(b"[ 5.0] hello\n", ("127.0.0.1", lt.NETCONSOLE_PORT))
        sender.close()
        deadline = time.monotonic() + 5
        while "hello" not in (self.dir / "netconsole.log").read_text():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        run.stop_receiver()
        self.assertTrue((self.dir / "netconsole.log").read_text().endswith(" [ 5.0] hello\n"))
        self.assertEqual(crashes, ["[ 5.0] hello"])      # every line goes to the crash trigger

    def test_lines_shown_before_a_reset(self):
        run = lt.Run(self.dir, "tester")
        run.event("start", phases=["bursts"], minutes=30, kernel="k", boot_id=BOOT_A)
        run.event("netconsole-set", phase="start", why="start", ok=True, boot=BOOT_A,
                  level_before=4, level=8, enabled=True,
                  settings={"dev_name": "usb", "local_ip": "10.42.0.2",
                            "remote_ip": "10.42.0.1", "remote_port": "6666"})
        run.phase = "bursts"
        run.take_sample(sample())
        with open(self.dir / "netconsole.log", "w") as log:
            log.write(f"2026-12-04T10:00:00Z === netconsole boot_id={BOOT_A}\n")
            for n in range(30):
                log.write(f"2026-12-04T10:01:{n:02d}Z [ {n}.0] line {n}\n")
            log.write(f"2026-12-04T10:03:00Z === netconsole boot_id={BOOT_B}\n")
            log.write("2026-12-04T10:03:01Z [ 9.0] load-test: netconsole to 10.42.0.1:6666\n")
        run.event("reset", phase="bursts", last_sample=run.last_time, boot_before=BOOT_A,
                  boot_after=BOOT_B, ssh_back_after_s=40)
        run.event("netconsole-set", phase="bursts", why="reset", ok=False,
                  error="no ARP entry for 10.42.0.1")
        run.close()
        text = lt.summary(self.dir)
        shown = text.split("  last 20 netconsole lines:\n", 1)[1].split("\n  kernel after")[0]
        self.assertEqual(shown.splitlines(), [f"    2026-12-04T10:01:{n:02d}Z [ {n}.0] line {n}"
                                              for n in range(10, 30)])
        self.assertIn("  netconsole set again: failed: no ARP entry for 10.42.0.1\n", text)


class Dumps(Folder):
    def test_crash_trigger(self):
        self.assertEqual(lt.crashed("[  190.1] remoteproc remoteproc1: crash detected in adsp: "
                                    "type fatal error"), "adsp")
        self.assertEqual(lt.crashed("2026-12-03T05:34:36Z [ 1.0] remoteproc remoteproc2: "
                                    "crash detected in cdsp: type watchdog"), "cdsp")
        self.assertIsNone(lt.crashed("[ 1.0] qcom_q6v5_pas: TZ force stop"))
        self.assertIsNone(lt.crashed("[ 1.0] remoteproc remoteproc0: recovering soccp"))

    def dumping_run(self, present):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.boot, run.phase = BOOT_A, "bursts"
        run.devcd_names = lambda: list(present)
        copied = []

        def copy(devcd, path):
            copied.append(devcd)
            path.write_bytes(b"x" * 1000)
            return 1000
        run.copy_devcd = copy
        old = lt.DUMP_GAP
        self.addCleanup(setattr, lt, "DUMP_GAP", old)
        lt.DUMP_GAP = 0.01
        return run, copied

    def test_crash_copies_every_dump_once(self):
        run, copied = self.dumping_run(["devcd1", "devcd2"])
        line = "[ 190.1] remoteproc remoteproc1: crash detected in adsp: type fatal error"
        run.copy_dumps("adsp", line, BOOT_A, "bursts")
        run.copy_dumps("cdsp", line.replace("adsp", "cdsp"), BOOT_A, "bursts")
        self.assertEqual(copied, ["devcd1", "devcd2"])
        events = lt.read_events(self.dir)
        self.assertEqual([e["kind"] for e in events], ["crash", "dumps", "crash", "dumps"])
        self.assertEqual(sorted(n.split("-adsp-")[1] for n in events[1]["saved"]),
                         ["devcd1.bin", "devcd2.bin"])
        self.assertEqual(len(list((self.dir / "dumps").iterdir())), 2)
        lines = lt.crash_lines(events, ("bursts", "bursts idle"))
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith(f"  crash detected in adsp at {events[0]['time']}: "
                                            "dump saved: dumps/"))
        self.assertIn("-adsp-devcd2.bin 1000 B", lines[0])
        self.assertEqual(lines[1], f"  crash detected in cdsp at {events[2]['time']}: "
                                   "no dump saved")

    def test_no_dump_appears(self):
        run, copied = self.dumping_run([])
        run.copy_dumps("soccp", "crash detected in soccp: type fatal error", BOOT_A, "bursts")
        self.assertEqual(copied, [])
        self.assertEqual(lt.read_events(self.dir)[-1]["saved"], {})

    def test_kernel_line_triggers_once_per_line(self):
        run, copied = self.dumping_run(["devcd0"])
        started = []
        run.copy_dumps = lambda *args: started.append(args)
        line = "[ 190.1] remoteproc remoteproc1: crash detected in adsp: type fatal error"
        run.kernel_line("[ 190.0] qcom_q6v5_pas: TZ force stop")
        run.kernel_line(line)
        run.kernel_line(line)           # the same line again after the stream restarts
        deadline = time.monotonic() + 2
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(started, [("adsp", line, BOOT_A, "bursts")])


def tz_area(cpus=4, counter=100, resets=1, text="", position=32, ring_len=512, irq=7,
            ring=None, magic=0x4C474244):
    """A made-up TZ log area: a tzdbg_t header, a 64-bit boot table, the reset table, an
    interrupt table of 32 slots with 32-bit counts for 8 CPUs, and a ring buffer that text
    was written into as TZ writes it (wrapping at ring_len), or the bytes ring."""
    data = bytearray(lt.TZ_LOG_SIZE)
    vmid = 44
    boot = vmid + 16 * 8
    reset = boot + 40 * cpus
    intr = reset + 8 * cpus + 4
    stride = 24 + 4 * 8
    wake = intr + 32 * stride
    start = wake + 8 * 8 + 8
    struct.pack_into("<10I", data, 0, magic, 0x00090003, cpus, vmid, boot, reset, intr,
                     start, ring_len, wake)
    for n in range(cpus):
        struct.pack_into("<6IQI", data, boot + 40 * n, *([counter + n] * 6), 0x80000000, 0)
        struct.pack_into("<2I", data, reset + 8 * n, 1, resets)
    struct.pack_into("<I", data, intr - 4, 2)
    for n, (number, desc) in enumerate(((0x20, b"Secure Timer"), (0x5, b"XPU"))):
        struct.pack_into("<HBBI16s8I", data, intr + n * stride, 1, 1, 0, number, desc,
                         *([irq + n] * 8))
    wraps = offset = 0
    if ring is not None:
        data[start:start + len(ring)] = ring
        offset = len(ring) % ring_len
    for byte in text.encode():
        data[start + offset] = byte
        offset += 1
        if offset == ring_len:
            offset, wraps = 0, wraps + 1
    if position == 32:
        struct.pack_into("<2I", data, start - 8, wraps, offset)
    else:
        struct.pack_into("<2H", data, start - 4, wraps, offset)
    return bytes(data)


TZ_BOOT = "".join(f"TZ boot line {n}\n" for n in range(5))
TZ_AREA = 0x14690000    # where the made-up pointer word says the area is
TZ_BUFFER = 0xd8100000  # the buffer of --tzlog copy, inside the made-up node tz-mem@d8000000
TZ_PATTERN = struct.pack("<I", 0x5aa5c33c) * 0x1000
# /proc/iomem as root reads it; the reserved-memory nodes of TzLog.machine go with it
TZ_IOMEM = """14680000-1468ffff : 14680000.sram sram@14680000
80000000-80bfffff : System RAM
  80010000-80a8ffff : Kernel code
  80a90000-80bfffff : reserved
81c00000-81ffffff : reserved
a0000000-bfffffff : System RAM
"""


def run_pages():
    """The page stages of the made-up area on this machine, as (stage, address, bytes)."""
    return list(lt.tz_stages(TZ_AREA, lt.mmap.PAGESIZE))[2:]


class TzLog(Folder):
    def test_read_phys_reads_aligned_words_across_pages(self):
        path = self.dir / "mem"
        data = bytes(range(256)) * 64
        path.write_bytes(data)
        self.assertEqual(lt.read_phys(path, 0x1720, 4), data[0x1720:0x1724])
        self.assertEqual(lt.read_phys(path, 0xff8, 0x1010), data[0xff8:0x2008])
        with self.assertRaises(ValueError):
            lt.read_phys(path, 0x1722, 4)

    def machine(self, area=None, pointer=TZ_AREA, carve=None, buffer=None):
        """A made-up laptop for the reader: a sparse file for /dev/mem with the pointer word,
        the area it names and the bytes buffer at TZ_BUFFER, /proc/iomem, a reserved-memory
        directory (with the node carve over the area if given) and the file of stage
        lines."""
        for name in ("DEVMEM", "IOMEM", "RESERVED", "TZ_STAGES"):
            self.addCleanup(setattr, lt, name, getattr(lt, name))
        lt.DEVMEM, lt.IOMEM = self.dir / "mem", self.dir / "iomem"
        lt.RESERVED, lt.TZ_STAGES = self.dir / "reserved-memory", self.dir / "stages.jsonl"
        with open(lt.DEVMEM, "wb") as file:
            file.seek(lt.TZ_LOG_POINTER)
            file.write(struct.pack("<I", pointer))
            if pointer:
                file.seek(pointer)
                file.write(tz_area(text=TZ_BOOT) if area is None else area)
            file.seek(TZ_BUFFER)
            file.write(buffer or bytes(lt.TZ_LOG_SIZE))
        lt.IOMEM.write_text(TZ_IOMEM)
        shutil.rmtree(lt.RESERVED, ignore_errors=True)
        lt.RESERVED.mkdir()
        (lt.RESERVED / "#address-cells").write_bytes(struct.pack(">I", 2))
        (lt.RESERVED / "#size-cells").write_bytes(struct.pack(">I", 2))
        (lt.RESERVED / "ranges").write_bytes(b"")
        nodes = {"linux,cma": None, "ramoops@a0000000": [(0xa0000000, 0x100000)],
                 "tz-mem@d8000000": [(0xd0000000, 0x1000), (0xd8000000, 0x200000)]}
        if carve:
            nodes[carve] = [(pointer, lt.TZ_LOG_SIZE)]
        for name, reg in nodes.items():
            (lt.RESERVED / name).mkdir()
            if reg:
                (lt.RESERVED / name / "reg").write_bytes(
                    b"".join(struct.pack(">2Q", *span) for span in reg))

    def laptop(self, *mode, acks=None):
        """The stage lines the reader prints in mode; every line acknowledged unless acks is
        given."""
        real, sys.stdout = sys.stdout, io.StringIO()
        try:
            self.assertEqual(lt.laptop_tzlog(list(mode), acks or io.StringIO("ack\n" * 99)), 0)
            text = sys.stdout.getvalue()
        finally:
            sys.stdout = real
        return [json.loads(line) for line in text.splitlines()]

    def test_stages_of_an_area(self):
        self.assertEqual(list(lt.tz_stages(0x14690800, 0x1000)), [
            ("first word", 0x14690800, 4), ("header", 0x14690804, 36),
            ("page 1", 0x14690828, 0x7d8), ("page 2", 0x14691000, 0x1000),
            ("page 3", 0x14692000, 0x1000), ("page 4", 0x14693000, 0x1000),
            ("page 5", 0x14694000, 0x800)])

    def test_laptop_reads_the_stages_in_order(self):
        area = tz_area(text=TZ_BOOT)
        self.machine(area)
        lines = self.laptop()
        plan = [("pointer", lt.TZ_LOG_POINTER), ("classify", TZ_AREA)] + [
            stage[:2] for stage in lt.tz_stages(TZ_AREA, lt.mmap.PAGESIZE)]
        self.assertEqual([(line["stage"], line["address"]) for line in lines], plan)
        self.assertEqual([name for name, _ in plan][:5],
                         ["pointer", "classify", "first word", "header", "page 1"])
        self.assertEqual([line.get("next") for line in lines],
                         [list(stage) for stage in plan[1:]] + [None])
        self.assertEqual(lines[0]["pointer"], TZ_AREA)
        self.assertEqual(lines[1]["where"], "neither")
        self.assertEqual(bytes.fromhex(lines[2]["raw"]), area[:4])
        self.assertEqual(bytes.fromhex(lines[3]["raw"]), area[4:40])
        self.assertEqual(bytes.fromhex("".join(line.get("raw", "") for line in lines)), area)
        self.assertTrue(all(line["boot"] == lines[0]["boot"] for line in lines))
        self.assertEqual([json.loads(line) for line in lt.TZ_STAGES.read_text().splitlines()],
                         lines)
        self.assertEqual(lt.TZ_STAGES.stat().st_mode & 0o777, 0o600)
        self.laptop("classify")         # the file keeps the lines of every read
        self.assertEqual(len(lt.TZ_STAGES.read_text().splitlines()), len(lines) + 2)

    def test_laptop_reads_no_stage_before_the_line_before_it_is_acknowledged(self):
        self.machine()
        reads, real, test = [], lt.read_phys, self
        self.addCleanup(setattr, lt, "read_phys", real)
        lt.read_phys = lambda path, address, size: reads.append(address) or real(path, address,
                                                                                 size)

        class Acks:
            """Acknowledges until left acknowledgements are used up; at each wait, the stage
            lines printed and saved so far are the stages read so far."""
            def __init__(self, left):
                self.left, self.waits = left, 0

            def readline(self):
                self.waits += 1
                printed = [json.loads(line) for line in sys.stdout.getvalue().splitlines()]
                saved = [json.loads(line) for line in lt.TZ_STAGES.read_text().splitlines()]
                test.assertEqual(len(printed), self.waits)
                test.assertEqual(saved[-self.waits:], printed)
                test.assertEqual(reads, [line["address"] for line in printed
                                         if line["stage"] != "classify"])
                self.left -= 1
                return "ack\n" if self.left >= 0 else ""
        acks = Acks(99)
        lines = self.laptop(acks=acks)
        self.assertEqual(acks.waits, len(lines) - 1)    # nothing waits after the last stage
        self.assertEqual(len(reads), len(lines) - 1)
        del reads[:]
        lines = self.laptop(acks=Acks(2))       # the line of the first word is not acknowledged
        self.assertEqual([line["stage"] for line in lines], ["pointer", "classify", "first word"])
        self.assertEqual(reads, [lt.TZ_LOG_POINTER, TZ_AREA])
        self.assertEqual(lines[-1]["next"], ["header", TZ_AREA + 4])

    def test_classification(self):
        self.machine()
        for address, where in ((0x80000000, {"where": "System RAM"}),
                               (0x80bfffff, {"where": "System RAM"}),
                               (0xbfff0000, {"where": "System RAM"}),
                               (0xd8000000, {"where": "carve-out", "name": "tz-mem@d8000000"}),
                               (0xd81ffffc, {"where": "carve-out", "name": "tz-mem@d8000000"}),
                               (0xd0000800, {"where": "carve-out", "name": "tz-mem@d8000000"}),
                               (0xa0000800, {"where": "carve-out", "name": "ramoops@a0000000"}),
                               (TZ_AREA, {"where": "neither"}),
                               (0x80c00000, {"where": "neither"}),
                               (0xd8200000, {"where": "neither"})):
            self.assertEqual(lt.tz_classify(address, TZ_IOMEM, lt.RESERVED), where, hex(address))

    def test_laptop_stops_at_the_classification_when_told(self):
        self.machine(carve="tz-diag@14690000")
        reads, real = [], lt.read_phys
        self.addCleanup(setattr, lt, "read_phys", real)
        lt.read_phys = lambda path, address, size: reads.append(address) or real(path, address,
                                                                                 size)
        lines = self.laptop("classify")
        self.assertEqual(lines[1:], [{"boot": lines[0]["boot"], "stage": "classify",
                                      "address": TZ_AREA, "where": "carve-out",
                                      "name": "tz-diag@14690000"}])
        self.assertEqual(lines[0]["next"], ["classify", TZ_AREA])
        self.assertEqual(reads, [lt.TZ_LOG_POINTER])
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.tz = [(0, lines, "")]
        run.tz_classify = True
        self.assertEqual(run.read_tzlog("start", BOOT_A), BOOT_A)
        self.assertEqual(run.tz_modes, [("classify",)])
        self.assertTrue(run.tz_on)
        event = lt.read_events(self.dir)[-1]
        self.assertEqual((event["result"], event["last_stage"]),
                         ("classified", ["classify", "0x14690000"]))
        self.assertNotIn("file", event)
        run.event("start", phases=["cpu"], minutes=1, kernel="k", boot_id=BOOT_A)
        run.close()
        text = lt.summary(self.dir)
        self.assertIn("TZ log, first read (start): pointer 0x14680720 reads 0x14690000, an "
                      "address in the carve-out tz-diag@14690000, last stage read: classify at "
                      "0x14690000: stopped after the classification, the area was not read\n",
                      text)
        self.assertNotIn("TZ log reads stopped", text)

    def test_laptop_pointer_0_and_a_stage_that_cannot_read(self):
        self.machine(pointer=0)
        lines = self.laptop()
        self.assertEqual(lines, [{"boot": lines[0]["boot"], "stage": "pointer",
                                  "address": lt.TZ_LOG_POINTER, "pointer": 0}])
        self.machine(pointer=TZ_AREA + 2)       # not a 32-bit aligned address
        lines = self.laptop()
        self.assertEqual([line["stage"] for line in lines], ["pointer", "classify", "first word"])
        self.assertEqual(lines[-1]["error"], "0x14690002 + 0x4 is not 32-bit aligned")
        self.assertNotIn("next", lines[-1])
        lt.DEVMEM = self.dir / "missing"
        lines = self.laptop()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0]["error"].startswith("[Errno 2]"))

    def test_the_script_and_the_acknowledgements_share_standard_input(self):
        source = b"import sys\nprint(sys.argv[1:], repr(sys.stdin.readline()), __name__)\n"
        result = subprocess.run([sys.executable, "-I", "-c", lt.stdin_script(len(source)),
                                 "_tzlog", "classify"], input=source + b"ack\n",
                                stdout=subprocess.PIPE, timeout=60)
        self.assertEqual(result.stdout.decode().strip(),
                         "['_tzlog', 'classify'] 'ack\\n' __main__")
        run = self.run_of(lt.Run(self.dir, "tester"))
        self.assertEqual(run.tzlog_argv(10)[-2], "tester@10.42.0.2")
        self.assertEqual(shlex.split(run.tzlog_argv(10)[-1]),
                         ["sudo", "python3", "-I", "-c", lt.stdin_script(10), "_tzlog"])
        self.assertEqual(shlex.split(run.tzlog_argv(10, "copy", "0xd8100000", "read")[-1])[-4:],
                         ["_tzlog", "copy", "0xd8100000", "read"])

    def reader_run(self, body):
        """A run whose TZ log reader is a made-up one on this machine: it takes the source
        from standard input as the real one does, then runs body."""
        reader = self.dir / "reader.py"
        reader.write_text("import hashlib, json, sys, time\n"
                          "source = hashlib.sha256(sys.stdin.buffer.read(int(sys.argv[1])))"
                          ".hexdigest()\n" + body)

        class ReaderRun(lt.Run):
            def tzlog_argv(self, length, *mode):
                return [sys.executable, "-I", str(reader), str(length)]
        return self.run_of(ReaderRun(self.dir, "tester"))

    def test_the_pi_acknowledges_each_stage_line(self):
        run = self.reader_run(
            "acks = []\n"
            "for n, stage in enumerate(('pointer', 'classify', 'first word')):\n"
            "    print(json.dumps({'stage': stage, 'address': n, 'source': source,\n"
            "                      'acks': list(acks)}), flush=True)\n"
            "    print('not a stage line', flush=True)\n"
            "    acks.append(sys.stdin.readline())\n"
            "sys.exit(3)\n")
        status, readings, other = run.tzlog_script()
        self.assertEqual(status, 3)
        self.assertEqual([(r["stage"], r["acks"]) for r in readings],
                         [("pointer", []), ("classify", ["ack\n"]),
                          ("first word", ["ack\n", "ack\n"])])
        self.assertEqual(readings[0]["source"],
                         hashlib.sha256((HERE / "load-test.py").read_bytes()).hexdigest())
        self.assertEqual(other, "\n".join(["not a stage line"] * 3))

    def test_a_reader_that_goes_away_or_does_not_answer(self):
        run = self.reader_run("print(json.dumps({'stage': 'pointer', 'address': 1}), flush=True)\n"
                              "sys.stdout.close()\nsys.stdin.close()\ntime.sleep(0.3)\n"
                              "sys.exit(255)\n")
        status, readings, other = run.tzlog_script()
        self.assertEqual((status, len(readings), other), (255, 1, ""))
        self.addCleanup(setattr, lt, "TZ_WAIT", lt.TZ_WAIT)
        lt.TZ_WAIT = 0.5
        run = self.reader_run("print(json.dumps({'stage': 'pointer', 'address': 1}), flush=True)\n"
                              "time.sleep(30)\n")
        status, readings, other = run.tzlog_script()
        self.assertEqual((status, len(readings), other), (None, 1, "no answer in 0.5 s"))

    def test_decode_plain_log(self):
        decoded = lt.decode_tzlog(tz_area(text=TZ_BOOT))
        self.assertEqual(decoded["state"], "plain")
        self.assertEqual(decoded["boot_layout"], "tzdbg_boot_info64_t")
        self.assertEqual(decoded["boot"][1]["pc_entry_cnt"], 101)
        self.assertEqual(decoded["resets"], [[1, 1]] * 4)
        self.assertEqual(decoded["int_layout"], "56 bytes, 32-bit counts")
        self.assertEqual(decoded["interrupts"], {"0x20 Secure Timer": [7] * 4, "0x5 XPU": [8] * 4})
        self.assertEqual(decoded["lines"], [f"TZ boot line {n}" for n in range(5)])
        self.assertEqual((decoded["ring"]["wrap"], decoded["ring"]["offset"]), (0, 75))
        text = lt.tz_state_text(decoded)
        self.assertTrue(text.startswith("plain: tzdbg_t magic 0x4c474244, version 0x00090003, "
                                        "4 CPUs, boot table tzdbg_boot_info64_t"))
        self.assertTrue(text.endswith("(32-bit position, wrap 0, offset 75), 5 lines"))
        self.assertEqual(lt.tz_reset_text(decoded), "cpu0 0x1/1, cpu1 0x1/1, cpu2 0x1/1, "
                                                    "cpu3 0x1/1")

    def test_decode_wrapped_ring_with_16_bit_position(self):
        text = "".join(f"line {n:03d} of a long log\n" for n in range(60))
        decoded = lt.decode_tzlog(tz_area(text=text, position=16))
        self.assertEqual(decoded["ring"]["format"], "16-bit")
        self.assertEqual(decoded["ring"]["wrap"], 2)
        self.assertEqual(decoded["lines"][-1], "line 059 of a long log")
        self.assertTrue(len(decoded["lines"]) < 60)
        self.assertTrue(all(line.startswith("line ") for line in decoded["lines"]))

    def test_decode_encrypted_zero_and_unreadable(self):
        encrypted = lt.decode_tzlog(tz_area(ring=bytes(range(128, 256)) * 4))
        self.assertEqual(encrypted["state"], "encrypted")
        self.assertEqual(encrypted["lines"], [])
        self.assertEqual(encrypted["boot"][0]["wb_entry_cnt"], 100)
        self.assertTrue(lt.tz_state_text(encrypted).startswith(
            "ring buffer encrypted (not text), header counters readable: tzdbg_t"))
        self.assertEqual(lt.decode_tzlog(bytes(lt.TZ_LOG_SIZE)), {"state": "zeros"})
        self.assertEqual(lt.tz_state_text({"state": "zeros"}), "all zeros")
        noise = bytes((n * 97 + 13) % 256 for n in range(lt.TZ_LOG_SIZE))
        unreadable = lt.decode_tzlog(noise)
        self.assertEqual(unreadable["state"], "unreadable")
        self.assertTrue(lt.tz_state_text(unreadable).startswith(
            "unreadable: no tzdbg_t header fits (encrypted or another layout), first words 0x"))
        self.assertEqual(lt.decode_tzlog(tz_area())["state"], "empty")

    def test_changes_and_survival(self):
        start = lt.decode_tzlog(tz_area(text=TZ_BOOT))
        kept = lt.decode_tzlog(tz_area(counter=500, resets=2, irq=9,
                                       text=TZ_BOOT + "TZ force stop soccp\n"))
        self.assertEqual(lt.tz_changes(start, kept)[0], "wb_entry_cnt: cpu0 100 -> 500, "
                         "cpu1 101 -> 501, cpu2 102 -> 502, cpu3 103 -> 503")
        self.assertIn("reset_cnt: cpu0 1 -> 2, cpu1 1 -> 2, cpu2 1 -> 2, cpu3 1 -> 2",
                      lt.tz_changes(start, kept))
        self.assertIn("interrupt 0x20 Secure Timer: cpu0 7 -> 9, cpu1 7 -> 9, cpu2 7 -> 9, "
                      "cpu3 7 -> 9", lt.tz_changes(start, kept))
        self.assertEqual(lt.tz_changes(start, start), [])
        self.assertTrue(lt.tz_survived(start, kept).startswith("yes: boot table counters"))
        fresh = lt.decode_tzlog(tz_area(counter=3, text="TZ boot line 0\n"))
        self.assertEqual(lt.tz_survived(kept, fresh),
                         "no: boot table counters 12036 -> 108, ring buffer bytes written 95 -> 15")

    def stage_lines(self, area, boot=BOOT_A, carve=None):
        """The stage lines of the reader for area on a made-up laptop running boot."""
        self.machine(area, carve=carve)
        return [dict(line, boot=boot) for line in self.laptop()]

    def test_start_read_saves_the_area(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        area = tz_area(text=TZ_BOOT)
        run.tz = [(0, self.stage_lines(area), "")]
        self.assertEqual(run.read_tzlog("start", BOOT_A), BOOT_A)
        self.assertTrue(run.tz_on)
        event = lt.read_events(self.dir)[-1]
        self.assertEqual((event["kind"], event["result"], event["pointer"], event["file"]),
                         ("tzlog", "read", "0x14690000", f"tzlog-{BOOT_A}.bin"))
        self.assertEqual(event["area_in"], {"where": "neither"})
        self.assertEqual(event["last_stage"][0], f"page {len(run_pages())}")
        self.assertNotIn("missing_stage", event)
        self.assertEqual((self.dir / f"tzlog-{BOOT_A}.bin").read_bytes(), area)
        self.assertEqual(run.tz_file(BOOT_A), f"tzlog-{BOOT_A}-2.bin")

    def test_refused_and_pointer_0(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        self.assertEqual(run.read_tzlog("start", BOOT_A), BOOT_A)
        self.assertTrue(run.tz_on)
        event = lt.read_events(self.dir)[-1]
        self.assertEqual(event["result"], "pointer 0")
        self.assertEqual(lt.tz_result_text(self.dir, event), "pointer 0x14680720 reads "
                         "0x00000000, last stage read: pointer at 0x14680720: no TZ log area")
        run.tz = [(0, [{"boot": BOOT_A, "stage": "pointer", "address": lt.TZ_LOG_POINTER,
                        "error": "[Errno 1] Operation not permitted"}], "")]
        run.read_tzlog("reset", BOOT_A)
        self.assertFalse(run.tz_on)
        event = lt.read_events(self.dir)[-1]
        self.assertEqual(event["result"], "refused")
        self.assertNotIn("last_stage", event)
        self.assertEqual(lt.tz_result_text(self.dir, event),
                         "refused (pointer not read): pointer at 0x14680720: [Errno 1] "
                         "Operation not permitted")
        run.read_tzlog("reset", BOOT_A)         # reads stopped: no new event
        self.assertEqual(len(lt.read_events(self.dir)), 2)

    def test_reset_is_put_down_to_the_stage_whose_line_is_missing(self):
        lines = self.stage_lines(tz_area(text=TZ_BOOT), carve="tz-diag@14690000")
        for got, missing, last, where in (
                (0, ["pointer", "0x14680720"], None, "pointer not read"),
                (1, ["classify", "0x14690000"], ["pointer", "0x14680720"],
                 "pointer 0x14680720 reads 0x14690000, last stage read: pointer at 0x14680720"),
                (2, ["first word", "0x14690000"], ["classify", "0x14690000"],
                 "pointer 0x14680720 reads 0x14690000, an address in the carve-out "
                 "tz-diag@14690000, last stage read: classify at 0x14690000"),
                (4, ["page 1", "0x14690028"], ["header", "0x14690004"],
                 "pointer 0x14680720 reads 0x14690000, an address in the carve-out "
                 "tz-diag@14690000, last stage read: header at 0x14690004"),
                (5, ["page 2", "0x14691000"], ["page 1", "0x14690028"],
                 "pointer 0x14680720 reads 0x14690000, an address in the carve-out "
                 "tz-diag@14690000, last stage read: page 1 at 0x14690028")):
            if got == 5 and lt.mmap.PAGESIZE != 0x1000:
                continue            # the second page starts elsewhere on this machine
            (self.dir / "events.log").unlink(missing_ok=True)
            run = self.run_of(FakeRun(self.dir, [BOOT_B]))
            run.tz = [(255, lines[:got], "")]
            self.assertEqual(run.read_tzlog("start", BOOT_A), BOOT_B)
            self.assertFalse(run.tz_on)
            events = lt.read_events(self.dir)
            self.assertEqual([e["kind"] for e in events], ["tzlog", "kernel", "pmic", "watchdog"])
            self.assertEqual((events[0]["result"], events[0]["boot_after"]), ("reset", BOOT_B))
            self.assertEqual(events[0]["missing_stage"], missing)
            self.assertEqual(events[0].get("last_stage"), last)
            self.assertNotIn("file", events[0])
            self.assertTrue(lt.tz_result_text(self.dir, events[0]).startswith(
                f"the laptop reset in the stage {missing[0]} at {missing[1]}, whose line did "
                f"not arrive ({where}), boot ID {BOOT_A} -> {BOOT_B}, SSH back after "),
                lt.tz_result_text(self.dir, events[0]))
            run.close()

    def test_reading_with_no_stages_recorded(self):
        self.assertEqual(lt.tz_result_text(self.dir, {
            "result": "reset", "pointer": "0x14690000", "boot": BOOT_A, "boot_after": BOOT_B,
            "ssh_back_after_s": 40}), "the laptop reset during the read (pointer 0x14680720 "
            f"reads 0x14690000), boot ID {BOOT_A} -> {BOOT_B}, SSH back after 40 s")

    def test_read_that_faults_or_gets_no_answer(self):
        lines = self.stage_lines(tz_area(text=TZ_BOOT))
        run = self.run_of(FakeRun(self.dir, [BOOT_A, None]))
        run.tz = [(135, lines[:3], "Bus error")]
        run.read_tzlog("start", BOOT_A)
        event = lt.read_events(self.dir)[-1]
        self.assertEqual((event["result"], event["status"], event["error"]),
                         ("faulted", 135, "Bus error"))
        self.assertEqual(lt.tz_result_text(self.dir, event), "faulted in the stage header at "
                         "0x14690004, whose line did not arrive (pointer 0x14680720 reads "
                         "0x14690000, an address in neither System RAM nor a carve-out, last "
                         "stage read: first word at 0x14690000), exit status 135: Bus error")
        self.assertFalse(run.tz_on)
        self.addCleanup(setattr, lt, "WAIT_SSH", lt.WAIT_SSH)
        lt.WAIT_SSH = -1
        run.tz = [(255, lines[:2], "")]
        self.assertIsNone(run.read_tzlog("start", BOOT_A))
        self.assertEqual(lt.tz_result_text(self.dir, lt.read_events(self.dir)[-1]),
                         "no SSH answer within -1 s, lost in the stage first word at "
                         "0x14690000, whose line did not arrive (pointer 0x14680720 reads "
                         "0x14690000, an address in neither System RAM nor a carve-out, last "
                         "stage read: classify at 0x14690000)")

    def test_reset_reads_again_and_the_summary_shows_it(self):
        quick_watch(self)
        run = self.run_of(FakeRun(self.dir, [BOOT_A, None, BOOT_B]))
        run.event("start", phases=["bursts"], minutes=1, kernel="k", boot_id=BOOT_A)
        start = tz_area(text=TZ_BOOT)
        after = tz_area(counter=500, resets=2, text=TZ_BOOT + "TZ force stop soccp\n")
        run.tz = [(0, self.stage_lines(start), ""), (0, self.stage_lines(after, BOOT_B), "")]
        run.read_tzlog("start", BOOT_A)
        run.phase = "bursts"
        run.take_sample(sample())
        run.reboot()
        self.assertEqual(run.watch(time.monotonic() + 5, tick=0.05), "reset")
        run.close()
        kinds = [e["kind"] for e in lt.read_events(self.dir)]
        self.assertEqual(kinds[kinds.index("reset"):], ["reset", "kernel", "pmic", "watchdog",
                                                        "tzlog", "cmdline", "domain-usage"])
        text = lt.summary(self.dir)
        last = run_pages()[-1]
        at = ("read 0x4000 bytes, pointer 0x14680720 reads 0x14690000, an address in neither "
              f"System RAM nor a carve-out, last stage read: {last[0]} at 0x{last[1]:08x}, ")
        self.assertIn(f"TZ log, first read (start): {at}tzlog-{BOOT_A}.bin: plain: tzdbg_t",
                      text)
        self.assertIn("  last ring buffer line: TZ boot line 4\n", text)
        reset = text.split("RESET in bursts")[1]
        self.assertIn(f"  TZ log after the reset: {at}tzlog-{BOOT_B}.bin: plain", reset)
        self.assertIn("    reset type/count per CPU: cpu0 0x1/2, cpu1 0x1/2", reset)
        self.assertIn("    kept the reading before the reset: yes: boot table counters 2436 -> "
                      "12036", reset)
        self.assertIn("      reset_cnt: cpu0 1 -> 2", reset)
        self.assertIn("    last 20 ring buffer lines not in the start reading:\n"
                      "      TZ force stop soccp\n", reset)

    def writes(self):
        """The addresses write_phys writes to from here on, in order."""
        writes, real = [], lt.write_phys
        self.addCleanup(setattr, lt, "write_phys", real)
        lt.write_phys = lambda path, address, data: writes.append(address) or real(path,
                                                                                   address, data)
        return writes

    def memory(self, address, size):
        with open(lt.DEVMEM, "rb") as file:
            file.seek(address)
            return file.read(size)

    def test_copy_stages(self):
        fill, low, high, arm = lt.tz_copy_stages(0x8d8100000, 0x1000, False)
        self.assertEqual(fill, ("fill", 0x8d8100000, 0x4000, TZ_PATTERN))
        self.assertEqual(low, ("address bits 0 to 31", 0x146807b0, 4, bytes.fromhex("000010d8")))
        self.assertEqual(high, ("address bits 32 to 63", 0x146807b4, 4,
                                bytes.fromhex("08000000")))
        self.assertEqual(arm, ("arm", 0x146807b8, 4, b"HLOS"))
        self.assertEqual(list(lt.tz_copy_stages(TZ_BUFFER, 0x1000, True))[:-4],
                         list(lt.tz_stages(TZ_BUFFER, 0x1000)))

    def test_copy_writes_in_order_each_after_the_line_before_is_acknowledged(self):
        self.machine()
        writes, test = self.writes(), self

        class Acks:
            """Acknowledges until left acknowledgements are used up; at each wait, the write
            stages printed and saved so far are the writes done so far."""
            def __init__(self, left):
                self.left = left

            def readline(self):
                printed = [json.loads(line) for line in sys.stdout.getvalue().splitlines()]
                saved = [json.loads(line) for line in lt.TZ_STAGES.read_text().splitlines()]
                test.assertEqual(saved[-len(printed):], printed)
                test.assertEqual(writes, [line["address"] for line in printed
                                          if line["stage"] != "check"])
                self.left -= 1
                return "ack\n" if self.left >= 0 else ""
        lines = self.laptop("copy", "0xd8100000", "fill", acks=Acks(99))
        order = [("check", TZ_BUFFER), ("fill", TZ_BUFFER), ("address bits 0 to 31", 0x146807b0),
                 ("address bits 32 to 63", 0x146807b4), ("arm", 0x146807b8)]
        self.assertEqual([(line["stage"], line["address"]) for line in lines], order)
        self.assertEqual([line.get("next") for line in lines],
                         [list(stage) for stage in order[1:]] + [None])
        self.assertEqual(writes, [address for _, address in order[1:]])
        self.assertEqual(lines[0]["name"], "tz-mem@d8000000")
        self.assertEqual([line.get("kept") for line in lines], [None, True, True, True, True])
        self.assertEqual([(line.get("wrote"), line.get("reads")) for line in lines[1:]],
                         [(None, None), (TZ_BUFFER, TZ_BUFFER), (0, 0),
                          (0x534f4c48, 0x534f4c48)])
        self.assertEqual(self.memory(TZ_BUFFER, 0x4000), TZ_PATTERN)
        self.assertEqual(self.memory(0x146807b0, 12),
                         struct.pack("<Q", TZ_BUFFER) + b"HLOS")
        self.assertEqual(self.memory(lt.TZ_LOG_POINTER, 4), struct.pack("<I", TZ_AREA))
        self.machine()
        del writes[:]
        lines = self.laptop("copy", "0xd8100000", "fill", acks=Acks(3))
        self.assertEqual(lines[-1]["stage"], "address bits 32 to 63")   # not acknowledged
        self.assertEqual(lines[-1]["next"], ["arm", 0x146807b8])
        self.assertEqual(writes, [TZ_BUFFER, 0x146807b0, 0x146807b4])
        self.assertEqual(self.memory(0x146807b8, 4), bytes(4))          # not armed

    def test_copy_refuses_a_buffer_in_system_ram_or_not_page_aligned(self):
        self.machine()
        writes = self.writes()
        for address, where, error in (
                (0x80100000, "System RAM", f"{lt.IOMEM} has the buffer inside System RAM"),
                (0x7fffe000, "neither", f"{lt.IOMEM} has the buffer inside System RAM"),
                (0xa0000000, "carve-out", f"{lt.IOMEM} has the buffer inside System RAM"),
                (TZ_BUFFER + 4, "carve-out", "the buffer address is not page aligned")):
            for mode in ("fill", "read"):
                lines = self.laptop("copy", hex(address), mode)
                self.assertEqual(lines, [dict(lines[0], stage="check", address=address,
                                              where=where, error=error)])
                self.assertNotIn("next", lines[0])
        self.assertEqual(writes, [])
        self.assertTrue(lt.system_ram(0x7fffe000, 0x80001fff, TZ_IOMEM))
        self.assertFalse(lt.system_ram(0x7fffc000, 0x7fffffff, TZ_IOMEM))
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.tz_copy = 0x80100000
        run.tz = [(0, self.laptop("copy", "0x80100000", "fill"), "")]
        with self.assertRaises(lt.Failure) as refused:
            run.read_tzlog("start", BOOT_A)
        self.assertEqual(str(refused.exception), "--tzlog copy: check at 0x80100000: "
                         f"{lt.IOMEM} has the buffer inside System RAM")
        event = lt.read_events(self.dir)[-1]
        self.assertEqual((event["kind"], event["result"], event["area_in"]),
                         ("tzcopy", "refused", {"where": "System RAM"}))
        self.assertFalse(run.tz_on)
        self.assertEqual(lt.tz_copy_first_lines(self.dir, [event]), [
            "TZ log copy (start): refused (buffer at 0x80100000, an address in System RAM): "
            f"check at 0x80100000: {lt.IOMEM} has the buffer inside System RAM",
            "  TZ log copy stopped for the rest of the run"])

    def copy_read(self, buffer, boot=BOOT_B, before=BOOT_A, got=None):
        """A run that reads the made-up buffer after a reset from boot before to boot; of the
        reader's lines the Pi gets the first got. (the run, its tzcopy event)."""
        self.machine(buffer=buffer)
        lines = [dict(line, boot=boot) for line in self.laptop("copy", "0xd8100000", "read")]
        (self.dir / "events.log").unlink(missing_ok=True)
        run = self.run_of(FakeRun(self.dir, [boot if got is None else BOOT_C]))
        run.tz_copy, run.tz_on = TZ_BUFFER, True
        run.tz = [(0 if got is None else 255, lines[:got], "")]
        run.read_tzlog("reset", boot, before)
        self.assertEqual(run.tz_modes, [("copy", "0xd8100000", "read")])
        return run, next(e for e in lt.read_events(self.dir) if e["kind"] == "tzcopy")

    def test_copy_buffer_with_the_magic_the_pattern_and_neither(self):
        log = tz_area(text=TZ_BOOT, magic=0x747a6461)
        run, event = self.copy_read(log)
        self.assertEqual((event["result"], event["buffer"], event["file"], event["boot_before"]),
                         ("armed", "copy", f"tzlog-{BOOT_A}.bin", BOOT_A))
        self.assertEqual((self.dir / f"tzlog-{BOOT_A}.bin").read_bytes(), log)
        self.assertTrue(run.tz_on)
        self.assertEqual(self.memory(TZ_BUFFER, 0x4000), TZ_PATTERN)    # written again
        self.assertEqual(self.memory(0x146807b0, 12), struct.pack("<Q", TZ_BUFFER) + b"HLOS")
        reset = {"kind": "reset"}
        at = "(buffer at 0xd8100000, an address in the carve-out tz-mem@d8000000, last stage " \
             "done: arm at 0x146807b8)"
        self.assertEqual(lt.tz_copy_lines(self.dir, [reset, event], reset), [
            f"  TZ log copy of the boot before: copy arrived, tzlog-{BOOT_A}.bin",
            "    " + lt.tz_state_text(lt.decode_tzlog(log)),
            "    reset type/count per CPU: cpu0 0x1/1, cpu1 0x1/1, cpu2 0x1/1, cpu3 0x1/1",
            "    last 20 ring buffer lines:"] + [f"      TZ boot line {n}" for n in range(5)] + [
            f"    armed again: buffer filled with the pattern and the copy armed {at}"])
        self.assertIn("plain: tzdbg_t magic 0x747a6461", lt.tz_state_text(lt.decode_tzlog(log)))
        (self.dir / f"tzlog-{BOOT_A}.bin").unlink()
        run, event = self.copy_read(TZ_PATTERN)
        self.assertEqual((event["result"], event["buffer"]), ("armed", "pattern"))
        self.assertNotIn("file", event)
        self.assertEqual(list(self.dir.glob("tzlog-*")), [])
        self.assertEqual(lt.tz_copy_lines(self.dir, [reset, event], reset)[0],
                         "  TZ log copy of the boot before: pattern still there, no copy arrived")
        run, event = self.copy_read(TZ_PATTERN[:-4] + bytes(4))
        self.assertEqual((event["buffer"], event["first_words"]),
                         ("neither", ["0x5aa5c33c"] * 8))
        run, event = self.copy_read(bytes(lt.TZ_LOG_SIZE))
        self.assertEqual((event["result"], event["buffer"]), ("armed", "neither"))
        self.assertEqual(list(self.dir.glob("tzlog-*")), [])
        self.assertEqual(self.memory(TZ_BUFFER, 0x4000), TZ_PATTERN)
        self.assertEqual(lt.tz_copy_lines(self.dir, [reset, event], reset)[:2], [
            "  TZ log copy of the boot before: neither a copy nor the pattern, first words "
            + " ".join(["0x00000000"] * 8),
            f"    armed again: buffer filled with the pattern and the copy armed {at}"])
        self.assertEqual(lt.tz_copy_lines(self.dir, [reset], reset), [])
        self.assertEqual(lt.tz_copy_lines(self.dir, [reset, reset, event], reset),
                         ["  TZ log copy: buffer not read after this"])

    def test_copy_reset_is_put_down_to_a_write(self):
        log = tz_area(text=TZ_BOOT, magic=0x747a6461)
        count = len(list(lt.tz_copy_stages(TZ_BUFFER, lt.mmap.PAGESIZE, True))) + 1
        for got, missing, last in (
                (0, ["check", "0xd8100000"], None),
                (1, ["first word", "0xd8100000"], ["check", "0xd8100000"]),
                (count - 4, ["fill", "0xd8100000"], None),
                (count - 3, ["address bits 0 to 31", "0x146807b0"], ["fill", "0xd8100000"]),
                (count - 2, ["address bits 32 to 63", "0x146807b4"],
                 ["address bits 0 to 31", "0x146807b0"]),
                (count - 1, ["arm", "0x146807b8"], ["address bits 32 to 63", "0x146807b4"])):
            run, event = self.copy_read(log, got=got)
            self.assertEqual((event["result"], event["boot_after"]), ("reset", BOOT_C))
            self.assertEqual(event["missing_stage"], missing)
            if last:
                self.assertEqual(event.get("last_stage"), last)
            self.assertFalse(run.tz_on)
            self.assertEqual("buffer" in event, got >= count - 4)   # the whole buffer was read
            events = lt.read_events(self.dir)
            self.assertEqual([e["kind"] for e in events], ["tzcopy", "kernel", "pmic", "watchdog"])
            self.assertEqual([kind for kind, *_ in lt.usb_windows(events)], ["reboot"])
        reset = {"kind": "reset"}
        lines = lt.tz_copy_lines(self.dir, [reset] + events, reset)
        self.assertEqual(lines[0], "  TZ log copy of the boot before: copy arrived, "
                                   f"tzlog-{BOOT_A}-4.bin")
        self.assertTrue(lines[-3].startswith(
            "    armed again: the laptop reset in the stage arm at 0x146807b8, whose line did "
            "not arrive (buffer at 0xd8100000, an address in the carve-out tz-mem@d8000000, "
            f"last stage done: address bits 32 to 63 at 0x146807b4), boot ID {BOOT_B} -> "
            f"{BOOT_C}, SSH back after "), lines[-3])
        self.assertEqual(lines[-2], "    TZ log copy stopped for the rest of the run")
        self.assertTrue(lines[-1].startswith("    PMIC after it: reset trigger PS_HOLD"))
        run.read_tzlog("reset", BOOT_C, BOOT_B)         # the copy stopped: no new event
        self.assertEqual(len(lt.read_events(self.dir)), 4)

    def test_copy_word_that_reads_back_differently(self):
        self.machine()
        lines = self.laptop("copy", "0xd8100000", "fill")
        lines[1]["kept"] = False
        lines[4].update(kept=False, reads=0)
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.tz_copy, run.tz = TZ_BUFFER, [(0, lines, "")]
        self.assertEqual(run.read_tzlog("start", BOOT_A), BOOT_A)
        event = lt.read_events(self.dir)[-1]
        self.assertEqual((event["result"], run.tz_on), ("not kept", False))
        self.assertEqual(lt.tz_result_text(self.dir, event), "written, but reading back "
                         "differently: fill at 0xd8100000; arm at 0x146807b8 (wrote 0x534f4c48, "
                         "reads 0x00000000) (buffer at 0xd8100000, an address in the carve-out "
                         "tz-mem@d8000000, last stage done: arm at 0x146807b8)")

    def test_copies_after_a_reboot_and_a_reset_in_the_summary(self):
        quick_watch(self)
        run = self.run_of(FakeRun(self.dir, [BOOT_A, BOOT_A, None, BOOT_B, BOOT_B, BOOT_B, None,
                                             BOOT_C]))
        run.event("start", phases=["idle"], minutes=1, kernel="k", boot_id=BOOT_A)
        run.tz_copy = TZ_BUFFER
        self.machine()
        armed = self.laptop("copy", "0xd8100000", "fill")
        clean = tz_area(text=TZ_BOOT, magic=0x747a6461)
        self.machine(buffer=clean)
        first = self.laptop("copy", "0xd8100000", "read")
        self.machine(buffer=tz_area(counter=500, resets=2, magic=0x747a6461,
                                    text=TZ_BOOT + "TZ force stop soccp\n"))
        second = self.laptop("copy", "0xd8100000", "read")
        run.tz = [(0, armed, ""), (0, first, ""), (0, second, "")]
        run.read_tzlog("start", run.boot_id())
        run.phase = "idle"
        run.take_sample(sample())
        run.rebooting = True
        run.reboot()
        self.assertEqual(run.watch(time.monotonic() + 5, tick=0.05), "reset")
        run.take_sample(sample(boot=BOOT_B))
        run.reboot(BOOT_C)
        self.assertEqual(run.watch(time.monotonic() + 5, tick=0.05), "reset")
        run.close()
        events = lt.read_events(self.dir)
        self.assertEqual([(e["why"], e.get("boot_before"), e.get("file")) for e in events
                          if e["kind"] == "tzcopy"],
                         [("start", None, None), ("reboot", BOOT_A, f"tzlog-{BOOT_A}.bin"),
                          ("reset", BOOT_B, f"tzlog-{BOOT_B}.bin")])
        self.assertEqual(run.tz_modes, [("copy", "0xd8100000", mode)
                                        for mode in ("fill", "read", "read")])
        text = lt.summary(self.dir)
        self.assertIn("TZ log copy (start): buffer filled with the pattern and the copy armed",
                      text)
        self.assertNotIn("TZ log, first read", text)
        reboot = text.split("  rebooted for --uptime at ")[1].split("RESET in idle")[0]
        self.assertIn(f"  TZ log copy of the boot before: copy arrived, tzlog-{BOOT_A}.bin\n"
                      "    plain: tzdbg_t magic 0x747a6461", reboot)
        self.assertIn("    last 20 ring buffer lines:\n      TZ boot line 0\n", reboot)
        self.assertNotIn("the first copy of the run", reboot)
        reset = text.split("RESET in idle")[1]
        self.assertIn(f"  TZ log copy of the boot before: copy arrived, tzlog-{BOOT_B}.bin\n",
                      reset)
        self.assertIn("    reset type/count per CPU: cpu0 0x1/2, cpu1 0x1/2", reset)
        self.assertIn("    counters changed against the first copy of the run:\n"
                      "      wb_entry_cnt: cpu0 100 -> 500", reset)
        self.assertIn("    last 20 ring buffer lines not in the first copy of the run:\n"
                      "      TZ force stop soccp\n", reset)
        self.assertIn("    armed again: buffer filled with the pattern and the copy armed",
                      reset)
        self.assertNotIn("TZ log after the reset", reset)

    def test_no_tz_reads_no_lines(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.event("start", phases=["cpu"], minutes=1, kernel="k", boot_id=BOOT_A)
        run.close()
        self.assertNotIn("TZ log", lt.summary(self.dir))

    def test_start_read_that_resets_moves_the_run_to_the_new_boot(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_B]))
        run.tz = [(255, [], "")]
        self.assertEqual(run.read_tzlog("start", BOOT_A), BOOT_B)
        run.event("start", phases=["cpu"], minutes=1, kernel="k", boot_id=BOOT_A)
        run.close()
        text = lt.summary(self.dir)
        self.assertIn("TZ log, first read (start): the laptop reset in the stage pointer at "
                      "0x14680720, whose line did not arrive (pointer not read), boot ID "
                      f"{BOOT_A} -> {BOOT_B}", text)
        self.assertIn("  TZ log reads stopped for the rest of the run\n", text)
        self.assertIn("  PMIC after it: reset trigger PS_HOLD", text)


class Remoteprocs(Folder):
    def test_remoteprocs_started_per_boot(self):
        run = lt.Run(self.dir, "tester")
        run.event("start", phases=["cpu"], minutes=1, kernel="k", boot_id=BOOT_A)
        for boot, names in ((BOOT_A, ("soccp", "adsp")), (BOOT_B, ("soccp", "adsp")),
                            (BOOT_C, ("soccp", "adsp", "cdsp"))):
            run.kernel.write(f"T === dmesg boot_id={boot}\n")
            for n, name in enumerate(names):
                run.kernel.write(f"T [    1.25] remoteproc remoteproc{n}: {name} is available\n")
                run.kernel.write(f"T [    1.26] remoteproc remoteproc{n}: powering up {name}\n")
        run.close()
        lines = lt.remoteproc_lines(lt.read_kernel(self.dir))
        self.assertEqual(lines, ["remoteprocs in the kernel log: soccp, adsp; cdsp not started",
                                 f"  DIFFERENT on boot {BOOT_C}: soccp, adsp, cdsp"])
        self.assertIn(lines[0], lt.summary(self.dir))
        self.assertEqual(lt.remoteproc_lines({}), [])


def tearDownModule():
    shutil.rmtree(HERE / "test-work", ignore_errors=True)


def target_domains(cl4, cl5, ss1):
    """A domain reading of the target device tree: CL4 and CL5 on two clusters, SS1."""
    out = {"power-domain-system": {"S0": {"name": "cluster-ss1", "usage": ss1, "rejected": 0}}}
    for n in range(2):
        out[f"power-domain-cpu-cluster{n}"] = {
            "S0": {"name": "cluster-cl4", "usage": cl4, "rejected": 0},
            "S1": {"name": "cluster-cl5", "usage": cl5 * n, "rejected": 0}}
    return out


def vetoes(ipi, history, bias):
    return {f"power-domain-cpu-cluster{n}": {"ipi": ipi, "history": history * (n + 1),
                                             "bias": bias} for n in range(2)}


class CommandLine(Folder):
    ARGS = "cpuidle_psci_domain.veto=1 qcom_q6v5_pas.keep_proxy=cdsp"

    def test_grub_dropin_text(self):
        self.assertEqual(lt.grub_dropin(self.ARGS).splitlines()[1],
                         'GRUB_CMDLINE_LINUX_DEFAULT="${GRUB_CMDLINE_LINUX_DEFAULT} '
                         'cpuidle_psci_domain.veto=1 qcom_q6v5_pas.keep_proxy=cdsp"')
        self.assertTrue(lt.grub_dropin(self.ARGS).startswith("#"))
        self.assertEqual(lt.cmdline_args("  a.b=1   c.d=x "), "a.b=1 c.d=x")
        for bad in ('a="b"', "a=$X", "a=`b`", "a=\\b", "", "a='b'"):
            with self.assertRaises(lt.argparse.ArgumentTypeError):
                lt.cmdline_args(bad)

    def test_cmdline_and_parameter_read_back(self):
        line = "BOOT_IMAGE=/boot/vmlinuz ro quiet " + self.ARGS
        self.assertTrue(lt.cmdline_has(line, self.ARGS))
        self.assertFalse(lt.cmdline_has("ro quiet cpuidle_psci_domain.veto=10", self.ARGS))
        self.assertEqual(lt.module_params(self.ARGS + " quiet foo-bar.baz_q"),
                         [("cpuidle_psci_domain.veto", "1"),
                          ("qcom_q6v5_pas.keep_proxy", "cdsp"), ("foo_bar.baz_q", "Y")])
        self.assertTrue(lt.param_reads("1", "Y"))
        self.assertTrue(lt.param_reads("off", "N"))
        self.assertFalse(lt.param_reads("1", "N"))
        self.assertTrue(lt.param_reads("cdsp", "cdsp"))
        self.assertFalse(lt.param_reads("cdsp", ""))
        self.assertFalse(lt.param_reads("10000", None))
        self.assertEqual(lt.late_names("qcom_q6v5_pas.late_boot=cdsp,adsp a.b=1"),
                         ["cdsp", "adsp"])
        self.assertEqual(lt.late_names(None), [])

    def test_laptop_reads_cmdline_and_parameters(self):
        root = self.dir / "module"
        (root / "cpuidle_psci_domain" / "parameters").mkdir(parents=True)
        (root / "cpuidle_psci_domain" / "parameters" / "veto").write_text("Y\n")
        old = lt.MODULES
        lt.MODULES = root
        self.addCleanup(setattr, lt, "MODULES", old)
        sys.stdout, out = open(self.dir / "out", "w"), sys.stdout
        try:
            lt.laptop_params(["cpuidle_psci_domain.veto", "qcom_q6v5_pas.pwr_state"])
        finally:
            sys.stdout.close()
            sys.stdout = out
        reading = json.loads((self.dir / "out").read_text())
        self.assertEqual({k: reading["params"][k] for k in ("cpuidle_psci_domain.veto",
                                                            "qcom_q6v5_pas.pwr_state")},
                         {"cpuidle_psci_domain.veto": "Y", "qcom_q6v5_pas.pwr_state": None})
        self.assertIn("cpuidle.governor", reading["params"])
        self.assertIn("cmdline", reading)

    def run_with_args(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A, BOOT_B]))
        run.cmdline = self.ARGS
        run.writes, run.commands = [], []
        run.write_laptop = lambda path, text: run.writes.append((path, text))

        def laptop(command, timeout=60, check=True):
            run.commands.append(command)
            if command == "sudo systemctl reboot":
                run.cmdline_now = "ro quiet " + self.ARGS
                run.param_values = {"cpuidle_psci_domain.veto": "Y",
                                    "qcom_q6v5_pas.keep_proxy": "cdsp"}
            return ""
        run.laptop = laptop
        run.wait_new_boot = lambda before: BOOT_B
        return run

    def test_set_check_and_remove(self):
        run = self.run_with_args()
        self.assertEqual(run.prepare_boot(BOOT_A), BOOT_B)
        run.check_cmdline("cmdline")
        run.remove_cmdline()
        run.remove_cmdline()
        self.assertEqual(run.writes, [(lt.GRUB_DROPIN, lt.grub_dropin(self.ARGS))])
        self.assertEqual(run.commands, ["sudo update-grub", "sudo systemctl reboot",
                                        f"sudo rm -f {lt.GRUB_DROPIN} && sudo update-grub"])
        events = lt.read_events(self.dir)
        self.assertEqual([e["kind"] for e in events],
                         ["cmdline-set", "reboot-asked", "kernel", "cmdline",
                          "cmdline-removed"])
        self.assertTrue(events[3]["ok"])
        self.assertEqual(events[3]["params"]["cpuidle_psci_domain.veto"],
                         {"asked": "1", "reads": "Y"})

    def test_early_parameter_is_checked_on_the_command_line(self):
        run = self.run_with_args()
        run.cmdline = "kvm-arm.mode=nvhe"
        run.cmdline_now = "ro quiet kvm-arm.mode=nvhe"
        run.check_cmdline("cmdline")
        event = lt.read_events(self.dir)[-1]
        self.assertTrue(event["ok"])
        self.assertTrue(event["params"]["kvm_arm.mode"]["cmdline_only"])
        write_events(self.dir, [("2026-12-07T10:00:00Z", "start", {"phases": [], "cmdline":
                                                                   "kvm-arm.mode=nvhe"}),
                                ("2026-12-07T10:00:01Z", "cmdline", dict(event, time=None))])
        events = lt.read_events(self.dir)
        self.assertIn("kvm_arm.mode: no /sys/module entry, checked on /proc/cmdline",
                      lt.cmdline_lines(events, events[0])[0])
        run.cmdline_now = "ro quiet"
        with self.assertRaises(lt.Failure):
            run.check_cmdline("cmdline")

    def test_args_not_taken_is_an_error_at_the_start_only(self):
        run = self.run_with_args()
        run.laptop = lambda command, timeout=60, check=True: ""     # the reboot keeps the line
        with self.assertRaises(lt.Failure):
            run.check_cmdline("cmdline")
        run.check_cmdline("reset")
        self.assertEqual([e["ok"] for e in lt.read_events(self.dir)], [False, False])

    def test_summary_gives_every_boot_and_the_check(self):
        write_events(self.dir, [
            ("2026-12-05T10:00:00Z", "start", {"phases": ["bursts"], "minutes": 30,
                                               "kernel": "k", "cmdline": self.ARGS}),
            ("2026-12-05T10:01:00Z", "cmdline", {
                "why": "cmdline", "boot": BOOT_A, "cmdline": "ro " + self.ARGS,
                "args": self.ARGS, "ok": True,
                "params": {"cpuidle_psci_domain.veto": {"asked": "1", "reads": "Y"}}}),
            ("2026-12-05T10:20:00Z", "cmdline", {
                "why": "reset", "boot": BOOT_B, "cmdline": "ro", "args": self.ARGS,
                "ok": False, "params": {}}),
            ("2026-12-05T10:40:00Z", "cmdline-removed", {"dropin": lt.GRUB_DROPIN})])
        lines = lt.cmdline_lines(lt.read_events(self.dir), lt.read_events(self.dir)[0])
        self.assertEqual(lines, [
            f"--cmdline {self.ARGS}: taken; cpuidle_psci_domain.veto reads Y",
            f"  NOT TAKEN on boot {BOOT_B} (reset)",
            "  GRUB drop-in removed at the end",
            "kernel command lines:",
            f"  {BOOT_A}: ro {self.ARGS}",
            f"  {BOOT_B}: ro"])


class LateStart(Folder):
    def test_decision(self):
        self.assertEqual(lt.late_decision({"a": True, "b": True}, 20.0, 90),
                         ("providers synced", []))
        self.assertEqual(lt.late_decision({"a": True, "b": False}, 20.0, 90), (None, ["b"]))
        self.assertEqual(lt.late_decision({"a": False, "b": False}, 90.5, 90),
                         ("uptime 90 s", ["a", "b"]))

    def test_laptop_waits_then_starts_offline_remoteprocs(self):
        platform, procs = self.dir / "platform", self.dir / "remoteproc"
        for name, synced, cells in (("1500000.interconnect", "1", "#interconnect-cells"),
                                    ("16e0000.interconnect", "0", "#interconnect-cells"),
                                    ("100000.clock-controller", "1", "#clock-cells"),
                                    ("a600000.usb", "0", None)):
            (platform / name / "of_node").mkdir(parents=True)
            (platform / name / "state_synced").write_text(synced + "\n")
            if cells:
                (platform / name / "of_node" / cells).write_bytes(b"")
        for n, (name, state) in enumerate((("soccp", "attached"), ("cdsp", "offline"))):
            (procs / f"remoteproc{n}").mkdir(parents=True)
            (procs / f"remoteproc{n}" / "name").write_text(name + "\n")
            (procs / f"remoteproc{n}" / "state").write_text(state + "\n")
        old = lt.PLATFORM, lt.REMOTEPROC, lt.read
        uptimes = iter(["80.0 1", "85.0 1", "91.0 1"])

        def read(path):
            return next(uptimes) if str(path) == "/proc/uptime" else old[2](path)
        lt.PLATFORM, lt.REMOTEPROC, lt.read = platform, procs, read
        self.addCleanup(lambda: setattr(lt, "PLATFORM", old[0])
                        or setattr(lt, "REMOTEPROC", old[1]) or setattr(lt, "read", old[2]))
        sys.stdout, out = open(self.dir / "out", "w"), sys.stdout
        try:
            lt.laptop_late(["cdsp"], 90, tick=0)
        finally:
            sys.stdout.close()
            sys.stdout = out
        reading = json.loads((self.dir / "out").read_text())
        self.assertEqual((reading["uptime_s"], reading["because"], reading["pending"],
                          reading["providers"]),
                         (91.0, "uptime 90 s", ["16e0000.interconnect"], 3))
        # a sysfs state file takes "start"; here the file just holds what was written
        self.assertEqual(reading["remoteprocs"], {"cdsp": {"before": "offline",
                                                           "after": "start"}})

    def test_run_starts_late_and_the_summary_says_when(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        run.start_late("start", "start")            # no late_boot: nothing
        run.late = ["cdsp"]
        run.start_late("reset", "bursts")
        self.assertEqual(run.late_calls, 1)
        lines = lt.late_lines(lt.read_events(self.dir))
        self.assertEqual(lines, [f"late start on boot {BOOT_A} at uptime 90 s, uptime 90 s; "
                                 "still pending: 16e0000.interconnect: cdsp offline -> running"])


class Vetoes(Folder):
    def test_veto_file(self):
        self.assertEqual(lt.veto_table("power-domain-system ipi 1 history 2 bias 3\n"
                                       "power-domain-cpu-cluster0 ipi 4 history 5 bias 6\n"
                                       "garbage\n"),
                         {"power-domain-system": {"ipi": 1, "history": 2, "bias": 3},
                          "power-domain-cpu-cluster0": {"ipi": 4, "history": 5, "bias": 6}})
        self.assertEqual(lt.veto_table(None), {})

    def test_vetoes_next_to_entries_and_states_entered(self):
        write_events(self.dir, [
            ("2026-12-05T10:00:00Z", "domain-usage", {
                "phase": "bursts", "boot": BOOT_A, "domains": target_domains(0, 0, 0),
                "vetoes": vetoes(0, 0, 0)}),
            ("2026-12-05T10:00:00Z", "phase-start", {"phase": "bursts", "seconds": 100}),
            ("2026-12-05T10:01:40Z", "domain-usage", {
                "phase": "bursts", "boot": BOOT_A, "domains": target_domains(1000, 500, 0),
                "vetoes": vetoes(10, 200, 3000), "at": "phase-end"}),
            ("2026-12-05T10:03:40Z", "domain-usage", {
                "phase": "bursts idle", "boot": BOOT_A,
                "domains": target_domains(1000, 2900, 240), "vetoes": vetoes(10, 200, 3240)})])
        events = lt.read_events(self.dir)
        lines = lt.domain_usage_lines(events, ("bursts", "bursts idle"))
        self.assertTrue(lines[0].endswith(
            "; vetoes: cpu-cluster0 ipi 10 history 200 bias 3000, cpu-cluster1 ipi 10 "
            "history 400 bias 3000"), lines[0])
        self.assertIn(entries("cpu-cluster1 cluster-cl5 500 (5.0/s, rejected 0)"), lines[0])
        self.assertTrue(lines[1].endswith("cpu-cluster0 ipi 0 history 0 bias 240, "
                                          "cpu-cluster1 ipi 0 history 0 bias 240"), lines[1])
        self.assertEqual(lt.entered_lines(events), [
            "states entered in the run: cluster-cl4 entered on all 2 domains; cluster-cl5 NOT "
            "entered on cpu-cluster0; cluster-ss1 entered on all 1 domains"])

    def test_no_veto_counts_no_veto_text(self):
        write_events(self.dir, [
            ("2026-12-05T10:00:00Z", "domain-usage", {"phase": "bursts", "boot": BOOT_A,
                                                      "domains": domains(0)}),
            ("2026-12-05T10:01:00Z", "domain-usage", {"phase": "bursts", "boot": BOOT_A,
                                                      "domains": domains(10)})])
        events = lt.read_events(self.dir)
        self.assertNotIn("vetoes", lt.domain_usage_lines(events, ("bursts", "bursts idle"))[0])
        self.assertEqual(lt.entered_lines(events), [
            "states entered in the run: cluster-cl4 entered on all 2 domains; cluster-cl5 not "
            "in the device tree; cluster-ss3 NOT entered on system"])

    def test_time_shares(self):
        def reading(when, boot, ms):
            doms = target_domains(10, 10, 10)
            for states in doms.values():
                for n, info in enumerate(states.values()):
                    info["time_ms"] = ms * (n + 1)
            return (when, "domain-usage", {"phase": "idle", "boot": boot, "domains": doms})
        write_events(self.dir, [reading("2026-12-06T10:00:00Z", BOOT_A, 1000),
                                reading("2026-12-06T10:02:00Z", BOOT_A, 61000)])
        line = lt.domain_usage_lines(lt.read_events(self.dir), ("idle", "idle idle"))[0]
        self.assertIn(entries("system cluster-ss1 0 (0.0/s, rejected 0, 50.0 % of the time)"),
                      line)
        self.assertIn(entries("cpu-cluster1 cluster-cl5 0 (0.0/s, rejected 0, 100.0 % of the "
                              "time)"), line)
        events = lt.read_events(self.dir)
        for e in events:
            for states in e["domains"].values():
                for info in states.values():
                    del info["time_ms"]
        self.assertNotIn("of the time", lt.domain_line("x", events))

    def test_firmware_sleep_counters(self):
        folder = self.dir / "qcom_stats"
        folder.mkdir()
        (folder / "apss").write_text("Count: 5311\nLast Entered At: 2\nLast Exited At: 3\n"
                                     "Accumulated Duration: 1223585463\n")
        (folder / "ddr_stats").write_text("DDR LPM Stat Name:0xd4\tcount:0\tDuration (ticks):0\n")
        self.assertEqual(lt.qcom_stats(folder), {"apss": {"count": 5311,
                                                          "duration": 1223585463}})
        self.assertEqual(lt.qcom_stats(self.dir / "none"), {})

        def reading(when, count):
            return (when, "domain-usage", {"phase": "idle", "boot": BOOT_A,
                                           "domains": target_domains(0, 0, 0),
                                           "stats": {"apss": {"count": count, "duration": 0},
                                                     "cxsd": {"count": 0, "duration": 0}}})
        write_events(self.dir, [reading("2026-12-07T10:00:00Z", 100),
                                reading("2026-12-07T10:01:40Z", 1100)])
        line = lt.domain_usage_lines(lt.read_events(self.dir), ("idle", "idle idle"))[0]
        self.assertTrue(line.endswith("; firmware sleeps: apss 1000 (10/s), cxsd 0 (0.0/s)"),
                        line)

    def test_pwr_state_lines(self):
        kernel = {BOOT_A: ["t qcom_q6v5_pas 32300000.remoteproc: pwr_state cdsp on sent to AOSS",
                           "t qcom_q6v5_pas 6800000.remoteproc: pwr_state adsp on: AOSS error "
                           "-110"], BOOT_B: ["t nothing"]}
        self.assertEqual(lt.pwr_state_lines(kernel), [
            f"AOSS pwr_state on boot {BOOT_A}: 1 sent, 1 errors",
            "  t qcom_q6v5_pas 6800000.remoteproc: pwr_state adsp on: AOSS error -110"])



class BootChecks(Folder):
    def test_tree_hash_leaves_out_chosen(self):
        root = self.dir / "base"
        (root / "chosen").mkdir(parents=True)
        (root / "cpus" / "cpu@0").mkdir(parents=True)
        (root / "compatible").write_bytes(b"asus\0")
        (root / "cpus" / "cpu@0" / "reg").write_bytes(b"\0\0\0\0")
        (root / "chosen" / "kaslr-seed").write_bytes(b"1234")
        first = lt.tree_hash(root)
        (root / "chosen" / "kaslr-seed").write_bytes(b"5678")
        self.assertEqual(lt.tree_hash(root), first)
        (root / "cpus" / "cpu@0" / "reg").write_bytes(b"\0\0\0\1")
        self.assertNotEqual(lt.tree_hash(root), first)

    def test_a_boot_on_another_tree_is_not_counted(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))
        trees = iter(["aaaa", "aaaa", "bbbb"])
        real = run.params_script

        def params(*names):
            reading = real(*names)
            reading["tree"] = next(trees)
            return reading
        run.params_script = params
        run.phase = "bursts run 1 wait"
        run.check_cmdline("start")
        run.phase = "bursts run 1"
        run.check_cmdline("reset")
        run.phase = "bursts run 2 wait"
        run.check_cmdline("reset")
        events = lt.read_events(self.dir)
        self.assertNotIn("same", events[0])
        self.assertTrue(events[1]["same"])
        self.assertFalse(events[2]["same"])
        self.assertIn("device tree bbbb (expected aaaa)", events[2]["differs"])
        start = {"repeat": 2, "phases": ["bursts run 1", "bursts run 2"]}
        self.assertEqual(lt.boots_not_counted(events, lt.run_parts(start, 2)[1]), [events[2]])
        self.assertEqual(lt.boots_not_counted(events, lt.run_parts(start, 1)[1]), [])
        self.assertIn("  DIFFERENT on boot", "\n".join(lt.tree_lines(events)))

    def test_dtb_is_installed_rebooted_and_put_back(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A, BOOT_B]))
        run.dtb = "/home/user/work/x.dtb"
        commands = []

        def laptop(command, timeout=60, check=True):
            commands.append(command)
            return "7.4-test\nabcdef0123456789\n" if "sha256sum" in command else ""
        run.laptop = laptop
        run.wait_new_boot = lambda before: BOOT_B
        self.assertEqual(run.prepare_boot(BOOT_A), BOOT_B)
        run.restore_dtb()
        run.restore_dtb()
        self.assertIn("sudo cp /home/user/work/x.dtb /boot/dtb-$R", commands[0])
        self.assertEqual(commands[1], "sudo systemctl reboot")
        self.assertIn("R=7.4-test; sudo cp /boot/dtb-$R.orig /boot/dtb-$R", commands[2])
        self.assertEqual(len(commands), 3)
        kinds = [e["kind"] for e in lt.read_events(self.dir)]
        self.assertEqual(kinds, ["dtb-set", "reboot-asked", "kernel", "dtb-restored"])
        self.assertEqual(lt.tree_lines(lt.read_events(self.dir))[0],
                         "--dtb /home/user/work/x.dtb (sha256 abcdef0123456789) installed and "
                         "booted")


class UsbDrops(Folder):
    def test_line_time(self):
        when = lt.usb_line_time("2026-12-07T01:31:45.123456+01:00 a14-bench kernel: dwc2 "
                                "3f980000.usb: new device is full-speed")
        self.assertEqual(when, lt.datetime.datetime(2026, 12, 7, 0, 31, 45, 123456))
        self.assertIsNone(lt.usb_line_time("2026-12-07T01:31:45+01:00 a14-bench kernel: other"))

    def test_follow_marks_the_first_line_after_a_gap(self):
        run = self.run_of(FakeRun(self.dir, [BOOT_A]))

        class Follower:
            stdout = ["2026-12-07T01:00:00.000000+01:00 k: dwc2 x: new device is full-speed\n",
                      "2026-12-07T01:00:05.000000+01:00 k: dwc2 x: new address 1\n",
                      "2026-12-07T01:00:25.000000+01:00 k: dwc2 x: new device is full-speed\n",
                      "2026-12-07T01:03:00.000000+01:00 k: dwc2 x: new device is full-speed\n"]
        run.follow_usb(Follower())
        self.assertEqual([e["at"] for e in lt.read_events(self.dir)],
                         ["2026-12-07T00:00:00.000Z", "2026-12-07T00:03:00.000Z"])

    def test_resets_from_boot_cycles(self):
        write_events(self.dir, [
            ("2026-12-07T10:00:00Z", "start", {"phases": ["bursts run 1"], "minutes": 30,
                                               "repeat": 1, "kernel": "k"}),
            ("2026-12-07T10:00:01Z", "reboot-asked", {"phase": "start"}),
            ("2026-12-07T10:00:03Z", "usb-drop", {"at": "2026-12-07T10:00:03.50Z",
                                                  "phase": "start"}),
            ("2026-12-07T10:00:40Z", "kernel", {"phase": "start", "release": "k"}),
            ("2026-12-07T10:02:00Z", "phase-start", {"phase": "bursts run 1", "seconds": 1800}),
            ("2026-12-07T10:05:27Z", "usb-drop", {"at": "2026-12-07T10:05:26.90Z",
                                                  "phase": "bursts run 1"}),
            ("2026-12-07T10:06:20Z", "reset", {"phase": "bursts run 1",
                                               "last_sample": "2026-12-07T10:05:20Z",
                                               "boot_before": "a", "boot_after": "b",
                                               "ssh_back_after_s": 30}),
            ("2026-12-07T10:20:00Z", "usb-drop", {"at": "2026-12-07T10:20:00.00Z",
                                                  "phase": "bursts run 1"})])
        events = lt.read_events(self.dir)
        reset = [e for e in events if e["kind"] == "reset"][0]
        self.assertEqual(lt.usb_drop_of(events, reset)["at"], "2026-12-07T10:05:26.90Z")
        self.assertEqual([e["at"] for e in lt.missed_resets(events)],
                         ["2026-12-07T10:20:00.00Z"])
        self.assertEqual(lt.usb_lines(events)[0], "laptop boot cycles in the Pi's USB log: 3 "
                         "(1 resets and 1 asked reboots counted by SSH; 1 more resets the SSH "
                         "check missed)")
        self.assertEqual(lt.burst_seconds(events, "bursts run 1"), (200.0, 1))
        self.assertEqual(lt.rate_line(1, 200.0), "1 reset in 200 s of bursts: one per 200 s")
        lines = lt.reset_lines(reset, [], {}, usb_drop=lt.usb_drop_of(events, reset),
                               usb_watched=True)
        self.assertEqual(lines[1], "  USB drop at 2026-12-07T10:05:26.90Z, 6.9 s after the last "
                         "sample")


if __name__ == "__main__":
    unittest.main()
