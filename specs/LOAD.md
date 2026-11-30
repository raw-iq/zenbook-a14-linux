# Zenbook A14 load test

## Goal

1. Find out whether the ASUS Zenbook A14 (UX3407NA) resets under sustained or bursty full load
   with the A14 kernel at full clocks (up to 3.42 and 4.03 GHz), on AC and on battery.
2. When it resets, the run keeps what the laptop was doing in its last seconds: load, clocks,
   temperatures, battery voltage, current and power, and the kernel log. A reset leaves nothing
   on the laptop (no kernel message, empty pstore), so these must leave the laptop as they are
   measured.
3. The result goes into specs/SETUP.md: either "no reset in the load test" with the run's numbers,
   or the conditions that reset it, which decide the next step (a kernel or device tree fix, or a
   cap as a stopgap).

A community image reports instant resets at full clocks under load
([kernelzeroday/zenbook-a14-x2-debian](https://github.com/kernelzeroday/zenbook-a14-x2-debian)),
cause unknown, and caps the CPU at 2.2 GHz. Turning a USB-C display plug over resets this laptop
the same way (#10). Setup installs no cap.

## Interface

`load/load-test.py`, Python 3 standard library only, runs on the Pi bench as root and reaches the
laptop over SSH at `10.42.0.2` (the bench's USB network) as the bench user, with the Pi's own SSH
key (`/srv/bench/test-install/id_ed25519`, made by the test install and already in the laptop's
`authorized_keys`). The laptop needs `stress-ng` and, for the GPU phase, `vkmark`; the script
installs missing packages with network sharing on (it turns sharing on for the install if it was
off, and off again afterwards) and records the install in `events.log`.

| Command | Action |
|---|---|
| `load-test.py run [--phase P] [--minutes N] [--note TEXT]` | Run the phases (all by default) and write the run directory; `--note` goes into `events.log` (such as how the bench is powered) |
| `load-test.py report DIR` | Print the summary of a run directory again |

Each run writes `/srv/bench/load/<UTC time>/` on the Pi: `samples.csv`, `kernel.log`,
`events.log` (phase starts and ends, resets, boot IDs) and `summary.txt`.

## Measurements

- **Samples, once a second,** printed by a small Python sampler started on the laptop over SSH
  and written by the Pi as they arrive: the per-policy current frequency, the load average, the
  highest temperature of every thermal zone group (cpu, gpu, others), battery `voltage_now`,
  `current_now`, `power_now` and `capacity`, AC online, and the boot ID.
- **Kernel log** streamed over a second SSH connection (`dmesg -w`).
- **A reset** is when both streams stop and the laptop answers SSH again with a new boot ID. The
  run records the time of the last sample, the boot ID before and after, and waits for SSH (up to
  5 minutes; the watchdog reboots a hang within 3) before the next phase.
- **PMIC reasons:** at the start of the run and after every reset, the run reads the power
  management chip's power-on, power-off, warm reset and fault reason registers over SPMI
  (`/sys/kernel/debug/spmi-*`, read only, as root) and writes them to `events.log`, raw and
  decoded (for example "undervoltage", "overtemperature", "watchdog", "power key"). The PMIC
  records why it last powered the board off or reset it, so this separates a power fault from a
  thermal one. The register addresses come from the PMIC's Linux driver and device tree
  (`qcom-pon` and the A14 device tree's PMIC nodes) and are named in `load/load-test.py` with
  their source. `load-test.py pmic` prints the same reading on its own, for use after a reset
  outside a run (such as one the owner ends with the power button).

## Phases

Each phase runs for `--minutes` (default 30), then 2 minutes idle.

1. **CPU sustained:** `stress-ng --cpu 0 --cpu-method matrixprod` on all 18 cores.
2. **CPU bursts:** full load on all cores for 2 s, idle for 2 s, repeated. Transient current spikes
   are the community image's suspected trigger, and a burst pattern makes the most of them.
3. **GPU:** `vkmark --winsys headless --run-forever` on the Adreno, alone, as root (the SSH user
   has no seat, so only root opens the render node). The device is the first one `vkmark -L` lists
   that is not llvmpipe; if there is none, the GPU does not render on this kernel, the phase is
   skipped and the summary says so.
4. **CPU and GPU together:** phases 1 and 3 at once.

## Tests

Tests run in their numbered order.

1. **Unattended.** Unit tests (`load/test_load_test.py`, made-up data, no SSH): parsing samples,
   detecting a reset from a stream that stops and a new boot ID, decoding PMIC reason bytes,
   and the summary.
2. **Unattended.** On AC: `run` with all phases at 30 minutes. The summary gives, per phase,
   the highest clocks reached, the highest temperatures, the lowest battery voltage and the
   highest power, and any reset with its last 10 samples, last 50 kernel log lines and the PMIC
   reasons read after it.
3. **Owner.** On battery (charger unplugged, battery above 60 %): the same run. The Pi cannot
   disconnect the charger, so the owner unplugs it before the run and plugs it back afterwards.

## Not in this test

USB-C plug events (#10) are left to their own issue; if the load test resets the laptop, the two
probably share a cause and #10 gets a note.
