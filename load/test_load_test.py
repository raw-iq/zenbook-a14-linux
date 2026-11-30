#!/usr/bin/env python3
"""Unit tests of load-test.py with made-up data; no SSH and no laptop."""

import csv
import importlib.util
import json
import shutil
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


def sample(boot=BOOT_A, mhz=3417.6, temp=70.0, volts=13.1, power=12.5, ac=1):
    return json.dumps({"boot": boot, "uptime": 100.0, "load": 17.5,
                       "freq": {"policy0": mhz, "policy6": 4032.0, "policy12": 4032.0},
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


class FakeRun(lt.Run):
    """A run whose laptop is a script: boot IDs answered in turn, no SSH."""

    def __init__(self, folder, answers):
        super().__init__(folder, "tester")
        self.answers = list(answers)
        self.restarts = []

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
        self.assertEqual([e["kind"] for e in events], ["streams-stopped", "reset", "pmic"])
        reset = events[1]
        self.assertEqual((reset["boot_before"], reset["boot_after"]), (BOOT_A, BOOT_B))
        self.assertEqual((reset["phase"], reset["last_sample"]), ("cpu", last))
        self.assertEqual(events[2]["last"]["power-on trigger"], "KPDPWR_N (power key) [0x0087]")
        self.assertEqual(events[2]["phase"], "cpu")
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

    def test_samples_keep_coming(self):
        run = self.run_of(FakeRun(self.dir, []))
        self.feed(run, BOOT_A, 1)
        self.assertEqual(run.watch(time.monotonic() + 0.1, tick=0.05), "done")
        self.assertFalse((self.dir / "events.log").exists())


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

    def test_no_reset(self):
        run = lt.Run(self.dir, "tester")
        run.event("start", phases=["cpu"], minutes=1, kernel="k", boot_id=BOOT_A)
        run.phase = "cpu"
        run.take_sample(sample())
        run.close()
        text = lt.summary(self.dir)
        self.assertTrue(text.endswith("no reset in the load test\n"))


def tearDownModule():
    shutil.rmtree(HERE / "test-work", ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
