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
| `load-test.py run [--phase P] [--minutes N] [--freq F] [--note TEXT]` | Run the phases (all by default) and write the run directory; `--note` goes into `events.log` (such as how the bench is powered); `--freq` holds the CPU clocks fixed (see Fixed frequency) |
| `load-test.py report DIR` | Print the summary of a run directory again |
| `load-test.py sweep --phase P --minutes N --floor F1,F2,... [--cap C] [--note TEXT]` | Run one phase once per floor value (see Floor and cap) |
| `load-test.py repeat --times N [run options]` | Repeat one run N times (see Repeats and time since boot) |
| `load-test.py pmic` | Read the PMIC's power-on and reset record from the laptop and print it, raw and decoded |

Each run writes `/srv/bench/load/<UTC time>/` on the Pi: `samples.csv`, `kernel.log`,
`events.log` (phase starts and ends, resets, boot IDs) and `summary.txt`.

## Measurements

- **Samples, once a second,** printed by a small Python sampler started on the laptop over SSH
  and written by the Pi as they arrive: the per-policy current frequency, the load average, the
  highest temperature of every thermal zone group (cpu, gpu, others), battery `voltage_now`,
  `current_now`, `power_now` and `capacity`, AC online, and the boot ID.
- **Kernel release** (`uname -r`) at the start of the run and after every reset, in `events.log`
  and the summary, so runs on different kernels can be compared.
- **Kernel log** streamed over a second SSH connection (`dmesg -w`).
- **A reset** is when both streams stop and the laptop answers SSH again with a new boot ID. The
  run records the time of the last sample, the boot ID before and after, and waits for SSH (up to
  5 minutes; the watchdog reboots a hang within 3) before the next phase.
- **PMIC reasons:** at the start of the run and after every reset, the run reads the power
  management chip's record of its power-ons, power-offs, warm resets and faults and writes it to
  `events.log`, raw and decoded (for example "undervoltage", "overtemperature", "watchdog",
  "power key"). The PMIC records why it powered the board off or reset it, so this separates a
  power fault from a thermal one. The A14's main PMIC (PMK8850, SPMI bus 0, SID 0) has a Gen3
  power-on (PON) block, which keeps no reason registers of its own: it writes a PON event log, a
  ring of 4-byte entries in its SDAM memory at 0x7400 and 0x7500, with each power-on trigger,
  reset trigger, reset type and fault reason. The run reads that log through the PMIC's regmap
  in debugfs (`/sys/kernel/debug/regmap/0-00/registers`, read only, as root; the kernel has no
  SPMI debugfs) and decodes it oldest first, then names the entries of the last power-off or
  reset before the current boot. A code or bit the sources do not name is printed raw and
  marked unknown. Addresses, the log format and the names come from the device tree
  (`pmk8850.dtsi`), Qualcomm's downstream `pmic-pon-log.c` and `qpnp-power-on.c`, and are
  named in `load/load-test.py` with their source. `load-test.py pmic` prints the same reading
  on its own, for use after a reset outside a run (such as one the owner ends with the power
  button). The summary shows, under each reset, the reading taken after it.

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
5. **Idle:** no load, samples only. It runs only when named with `--phase idle`, not with all
   phases.

## Fixed frequency

The first two runs reset only when the CPU load changed: 42 s into the idle after 30 minutes of
sustained load, and 13 s into the bursts, at 49 and 83 C, with the battery not discharging. Load
changes also change the CPU clocks and their supply voltage, so `--freq` takes them out:

- `--freq max` sets every cpufreq policy's `scaling_min_freq` and `scaling_max_freq` to its
  `cpuinfo_max_freq`; `--freq KHZ` sets both to the highest frequency in the policy's
  `scaling_available_frequencies` that is not above KHZ.
- The run writes the settings before the first phase, checks them once a second through the
  samples (a policy whose current frequency leaves the fixed value by more than 1 % is recorded
  in `events.log`), and writes them again after every reset, because a boot restores the
  defaults. At the end it restores the values it read before.
- With load steps still present but no frequency or voltage steps, a run without resets points at
  the clock and voltage changes; resets that remain point at the load steps themselves.

With `--freq max` neither 7.4-rc4 nor 7.4-rc5 reset, while both reset twice without it. The
clocks did not stay at max: firmware below cpufreq lowered them under load (down to 1.1 GHz in
bursts, for 1 to 3 s at a time). What `--freq max` removed is the drop to the idle clocks and
the climb back from them.

## Floor and cap

To find which clocks the resets need, the floor and the cap are set apart:

- `--floor F` sets only `scaling_min_freq` (to `max` or the highest available frequency not
  above F kHz); `--cap F` sets only `scaling_max_freq` the same way. `--freq F` is
  `--floor F --cap F`. The run records, restores and re-applies them after a reset as for
  `--freq`, and records departures from the floor (a policy more than 1 % below it) and the cap
  (more than 1 % above it).
- `load-test.py sweep --phase bursts --minutes N --floor F1,F2,... [--cap C]` runs the phase
  once per floor value, in order, each with `--minutes` of load and the 2 minutes of idle,
  in one run directory; the summary has one line per step with its floor, cap, resets and the
  seconds to the first reset.

## Repeats and time since boot

The floor sweep reset at 5 of 6 floors, including max, which had run 30 minutes of bursts
without a reset twice before; the 2.2 GHz floor and a 2.2 GHz cap alone each ran 10 minutes
without one. Every sweep step after the first started a few minutes after a reset, while the
clean max runs started on boots that had been up for over an hour, and two boots during other
tests reset about 50 s after starting with no load at all. A single run per setting cannot
tell these apart, so the test repeats runs and controls the time since boot:

- `run --uptime S` starts the first phase when the laptop has been up for S seconds: if it has
  been up longer, the run reboots it (`systemctl reboot`) and waits. The summary records the
  uptime at the start of each phase and at each reset.
- `load-test.py repeat --times N [run options]` does the same run N times into one run
  directory and summarises, per setting, the runs with a reset, the median time to the first
  reset and the uptime at each reset.

## Idle states

Test 6 reset in 3 of 3 runs at default limits whether the run started 2 minutes or an hour
after boot, and in 1 of 3 with the 2.2 GHz cap. Two resets came with no load, at uptime 15 s
and 111 s. Each time the samples stopped 0 to 20 s before the reset, the kernel log and pstore
were empty, and the PMIC read PS_HOLD with no fault, which is what the 30 s hardware watchdog
(`qcom_wdt`, petted by systemd) gives when the whole system stops. A hang of every CPU at once
points at the deep CPU idle state (`cpu-sleep-0`, power collapse), which the CPUs enter after
load ends and at idle.

- `run --idle wfi` disables every cpuidle state except state 0 (WFI) on every CPU, through
  `/sys/devices/system/cpu/cpu*/cpuidle/state*/disable`. The run records the states' previous
  settings, restores them at the end, and re-applies the setting after a reset, as for `--freq`.
  The summary names the states disabled and, per phase, the usage count of each state from the
  same files, so it shows that no CPU entered a disabled state.
- `repeat` passes `--idle` on to each run.

Test 7 ran 3 of 3 runs without a reset with only WFI, and the laptop reset within 4 minutes of
the run turning `cpu-sleep-0` back on. To find which CPUs hang in it, the setting can be
limited to some CPUs:

- `--idle-cpus LIST` (a kernel CPU list such as `0-5,12`; default all) applies `--idle wfi`
  only to the CPUs listed; the others keep their idle states as they were. The summary names
  the CPUs limited and gives the usage counts per CPU group (the CPUs of each cpufreq policy).

## Domain idle states

`cpu-sleep-0` is also the CPUs' power-domain state: in PSCI OS-initiated mode, once every CPU
of a cluster is in it the cluster can enter `cluster-cl5` (`0x01000054`), and once every
cluster is, the system domain can enter `cluster-ss3` (`0x0200c354`, RPMh sleep and CX
collapse). Disabling `cpu-sleep-0` also blocks both. A Lenovo Yoga Slim 7x Gen 11 (glymur)
on linux-arm-msm reports the same silent reset 15 s to 3 min after heavy load, cured by removing
SS3 from the system domain. The genpd governor enters a domain state only if its entry plus
exit latency is within the CPU latency QoS limit, so a limit separates the three levels
without a reboot: 5000 us allows `cpu-sleep-0` (500) and CL5 (4000) but not SS3 (7200);
1500 us allows only `cpu-sleep-0`.

- `run --latency US` holds `/dev/cpu_dma_latency` open on the laptop with US microseconds for
  the whole run, and opens it again after a reset. `repeat` passes it on to each run.
- Every run, with or without `--latency`, reads `usage` and `rejected` of each state in
  `/sys/kernel/debug/pm_genpd/*/idle_states` (or the equivalent `pm_genpd_summary` fields) for
  the system and cluster domains at each phase start, after each reset and at the end of each
  idle; the summary gives the entries per domain state per phase, counted within a boot as
  for the cpuidle states.
- After each reset the run reads `/sys/class/watchdog/watchdog0/bootstatus`, and the summary
  gives it under the reset: nonzero means the watchdog caused it.

## Cluster idle state CL4

Test 9 stopped the resets by keeping the clusters out of CL5. The firmware's ACPI tables offer
Windows two cluster states on every cluster, CL4 (`0x01000044`, residency 2500 us, wake latency
500 us) and CL5 (`0x01000054`), and Windows on this laptop does not reset. The device tree for
this SoC has only CL5, so a Linux cluster that goes idle has no other state to enter. The X1E
device tree has CL4 below CL5. Two device tree variants of the released kernel test whether CL4
changes the resets; they need a new device tree blob, not a new kernel.

- Variant A, CL4 only: a domain idle state `cluster_cl4` (`compatible = "domain-idle-state"`,
  `idle-state-name = "cluster-cl4"`, `arm,psci-suspend-param = <0x01000044>`, entry latency
  350 us, exit latency 500 us, minimum residency 2500 us, the X1E values), and each cluster
  domain's `domain-idle-states` set to `<&cluster_cl4>`. The firmware enters a system state only
  when every cluster is in CL5, so SS3 is not entered.
- Variant B, CL4 and CL5: the same `cluster_cl4` node, and each cluster domain's
  `domain-idle-states` set to `<&cluster_cl4 &cluster_cl5>`, CL5 unchanged. This is the set the
  firmware offers Windows.
- The variant blob is built from the released kernel's source on the build machine, never on
  the laptop, and installed in place of the released kernel's `/boot/dtb-<release>`, with the
  original kept beside it and put back after the test. A reset then boots the same variant.
- The summary lists the state names of each domain from the first domain reading, and marks
  any later reading whose names differ, so a run shows which device tree it ran on.

## Cluster entry rate

Variants A and B both reset in 3 of 3 runs, so any cluster state causes the resets, not CL5
alone. Every one of those resets was a PS_HOLD reset with no PMIC fault and a watchdog boot
status of 0: the SoC reset itself, and no rail fault reached the PMIC. In one run TZ
force-stopped soccp ("TZ force stop"), then the adsp and cdsp reported a fatal error from TZ,
2 s before the reset.

Windows on this laptop enters CL4 and CL5 on every cluster and runs the same bursts without a
reset. A Windows power trace of 2 minutes idle, 2 minutes of bursts and 2 minutes idle counted
about 100 to 230 cluster-state entries a second per cluster at idle and 60 to 90 in bursts. That
boot had made 10.2 million cluster entries in 7 hours without a reset. Linux in test 10 made
about 9,700 a second across the three clusters (1.85 million by the reset at uptime 190 s), so
an idle period on Linux lasts 100 to 600 us on average. The genpd governor checks a domain
state's minimum residency against the next timer only, so it enters a cluster state even when
an interrupt ends the idle period long before the residency.

The tests below separate the possible causes, cheapest first:

- **Lost timer:** neither this device tree nor the X1E one marks `cpu-sleep-0` with
  `local-timer-stop`, so Linux assumes each CPU's arch timer keeps running while its cluster is
  off. If it stops, a CPU can sleep through a deadline. Variant D is variant A with
  `local-timer-stop;` added to `cpu_c4`; Linux then wakes the CPUs through the broadcast timer
  (`arm,armv7-timer-mem`, already in the device tree).
- **Entry rate:** variant C is variant A with the CL4 minimum residency raised from 2500 to
  20000 us (latencies unchanged), so the governor enters CL4 less often. It counts only if the
  rate falls well below test 10's.
- **Rate against current:** if variant C stops the resets, variant A runs again with every
  policy fixed at its lowest clock. Resets that remain point at the rate of cluster entries
  itself (a firmware handshake that fails when power-downs follow each other too fast); none
  point at current steps when a cluster wakes into a burst.
- **A subsystem's missing vote:** if variant C still resets, variant A runs with one remoteproc
  at a time kept from starting: cdsp, then adsp, then soccp. Each is a variant blob with that
  remoteproc node's `status = "disabled"`, never a driver unbind on the running system. A
  disabled soccp also stops what it serves (battery and USB-C reports); the summary notes it.

Rules for these runs:

- Variants C and D, and the remoteproc variants, are built and installed as variant A is (see
  Cluster idle state CL4), one at a time, with the original blob put back after each test.
- `--freq min` sets every policy's `scaling_min_freq` and `scaling_max_freq` to its
  `cpuinfo_min_freq`, the counterpart of `--freq max`.
- No reading can be taken after a reset on the boot that reset, so the run also reads the
  domain counts every 10 s over one SSH connection for the whole run and records the last of
  these readings before each reset. It also reads them at the end of each phase's load, before
  the idle.
- The summary gives, per phase and per domain state, the entries per second (the entries
  counted in the phase divided by the seconds they were counted over: from the phase start to
  its end, or to the last reading before its reset), next to the entry counts. The idle after
  the phase gets a line of its own.

Two more tests cover causes the variants do not:

- **Clock requests to a cluster that is off:** `--freq max` stopped the resets with CL5 on
  7.4-rc4 and rc5, and the 2.2 GHz cap cut them to 1 of 3. With fixed clocks Linux makes no clock
  requests during the run. Variant A with `--freq max` tests whether clock requests while a
  cluster is powered down are part of the trigger.
- **USB-C plug events (#10):** turning a USB-C display plug over resets the laptop the same
  silent way, and soccp handles USB-C. If the plug resets stop with cluster states kept off,
  #10 and #12 share a cause. A phase `idle` (no load, samples only, for `--minutes`) gives the
  owner a run to turn the plug over in; `--note` records what the owner does.

## cdsp and cluster power-down

Test 15 stopped the resets with only the cdsp kept from starting: 0 of 3 runs reset on
variant A with the cdsp disabled, while the clusters entered CL4 6,700 to 7,400 times a second
under load, as often as in the runs that reset. In tests 13 and 16 netconsole caught the same
order before a reset: TZ force-stops soccp, then the cdsp and adsp report a fatal error from
TZ. Test 16 also reset once before any load, at uptime 46 s. The resets therefore need both a
cluster state and a running cdsp, and the entry rate alone does not cause them. Two questions
follow for the load test: whether disabling the cdsp also stops the resets on the released
device tree (CL5 and SS3), which would make it a workaround for daily use, and what TZ records
when it stops soccp.

- Variant E is the released device tree with the cdsp remoteproc node's `status = "disabled"`,
  built and installed as the other variants are. The summary notes that the cdsp did not start
  (no `remoteproc` for it in the kernel log).

## TZ log

TZ keeps a diagnostic area that Qualcomm's own kernel reads through its `tz_log` driver. An
IMEM word at `0x14680720` (inside the device tree's `qcom,glymur-imem` region at `0x14680000`)
holds the 32-bit physical address of that area. The area starts with a `tzdbg_t` header: per-CPU
warm-boot, power-collapse and PSCI entry and exit counters, per-CPU reset type and reset count,
interrupt counts and a ring buffer of text. If the firmware encrypts the log, only the header
counters are readable. It is unknown whether the area survives a PS_HOLD reset.

- The TZ log is read only when asked, with `--tzlog` on `run` and `repeat` (off by default):
  every read so far, in LOAD tests 17 and 19 and CLUSTER-FIX tests 3 and 4, reset the laptop
  before the pointer word was returned, so a run without the option leaves TZ alone.
- With `--tzlog`, the run reads the TZ log at the start of the run and after every reset,
  through a read-only `mmap` of `/dev/mem` on the laptop, as root, in aligned 32-bit words. A
  `read()` of `/dev/mem` (as `dd` does) cannot reach IMEM: on arm64 it returns EFAULT for any
  address outside the kernel's linear map (`valid_phys_addr_range`), and IMEM is not in it.
- The read is in stages. The reader on the laptop prints one JSON line per stage, appends the
  line to `/var/log/a14-tzlog.jsonl` (mode 0600) with `fsync`, and reads the next stage only
  after the Pi has acknowledged the line on the reader's standard input. The Pi sends the
  reader's source first on that same standard input, and then one line per acknowledgement.
  The stages:
  1. `pointer`: the pointer word at `0x14680720` alone. A pointer of 0 ends the read.
  2. `classify`: the address the pointer holds, classified with no memory read as inside a
     `reg` range of a node under the live device tree's `reserved-memory`
     (`/sys/firmware/devicetree/base/reserved-memory`; a carve-out, with the node's name),
     else inside a `System RAM` range of `/proc/iomem`, else neither.
  3. `first word`: the first 32-bit word of the area.
  4. `header`: the other nine words of the `tzdbg_t` header.
  5. `page 1`, `page 2`, ...: the rest of the area (`0x4000` bytes from the pointer, which
     hold the tables and the ring buffer), one stage per page of memory.
- `--tzlog classify` stops after the `classify` stage, so nothing but the pointer word is
  read.
- A reset, a fault or a lost connection during the read is attributed to the stage whose line
  the Pi did not receive (`pointer` if none arrived): the summary names that stage with its
  address, and for every read the last stage that read.
- If every stage reads, the Pi saves the area's raw bytes as `tzlog-<boot id>.bin` in the run
  directory. The bytes stay on the Pi; they are never committed or posted.
- The Pi decodes the header with the `tzdbg_t` layout of Qualcomm's `tz_log.c` and the ring
  buffer as text. The summary shows, under each reset, the reset type and count per CPU, the
  counters that changed against the reading at the run start, and the last 20 ring buffer lines
  that differ from the start reading. A log that reads as encrypted or as zeros, or a pointer
  of 0, is reported as such.
- `--tzlog copy ADDRESS` gets the log through QTEE's start-up copy instead: at start-up QTEE
  copies the old area (`0x4000` bytes) to the buffer whose address the OS left at IMEM
  `0x146807b0`, if `0x146807b8` holds `HLOS` (`0x534f4c48`). In this mode the diag area and
  its pointer word are never read. ADDRESS is a buffer of `0x4000` bytes outside Linux's
  memory (a `no-map` reserved region). The same staged reader does the work, with every stage
  acknowledged, appended to the file on the laptop and attributed as above:
  1. `check`: no memory access. ADDRESS is classified as in the `classify` stage; an ADDRESS
     that is not page aligned, or whose `0x4000` bytes touch a `System RAM` range of
     `/proc/iomem`, is refused here and the run ends before anything is written.
  2. After a reset or reboot only: `first word`, `header`, `page 1`, ...: the buffer is read.
  3. `fill`: the buffer is filled with the pattern word `0x5aa5c33c` and read back.
  4. `address bits 0 to 31` and `address bits 32 to 63`: ADDRESS is written to `0x146807b0`
     as a 64-bit value, low word first, each word read back.
  5. `arm`: `HLOS` is written to `0x146807b8` last, since it is what arms the copy, and read
     back.
- The copy is armed at the start of the run (stages 1, 3, 4 and 5) and after every reset or
  reboot (all stages). A buffer read after a reset or reboot is one of: a copy (its first
  word is the `tzdbg_t` magic `0x747a6461`), which the Pi saves as `tzlog-<boot id>.bin`
  under the ID of the boot before and decodes as any TZ log; the pattern (every word still
  the pattern: no copy arrived); or neither, reported with its first eight words. The summary
  says which under each reset and each reboot the run asked for. For a copy it gives the reset
  type and count per CPU, and the last 20 ring buffer lines; from the second copy of the run
  on, the counters and ring buffer lines are those that differ from the run's first copy. A
  written word that reads back differently is reported with both values.
- A clean reboot with the copy armed is a run with `--uptime S` on a laptop that has been up
  longer than S seconds: the run arms the copy at the start, reboots the laptop for the
  uptime, and reads the buffer after the reboot.
- The kernel may refuse the mapping (`CONFIG_STRICT_DEVMEM` refuses System RAM, and
  `CONFIG_IO_STRICT_DEVMEM` the IMEM the `mmio-sram` driver claims), and an access to memory the
  hypervisor or TZ owns can fault or reset the laptop. The first read on a kernel is therefore a step of its own on an
  idle laptop, before any load; if it is refused, faults or resets the laptop, the run reports
  that, stops reading the TZ log for the rest of the test and goes on.

## Reset capture

The kernel log streamed over SSH and the samples stop 0 to 20 s before a reset, and pstore is
empty, so the last seconds before a reset are missing. Two captures run in every run:

- **netconsole:** at the start of the run and after every reset, the run loads `netconsole` on
  the laptop and configures a target through configfs that sends every kernel message over UDP
  to the Pi's address on the bench's USB network, with the console log level at 8 for the run
  and the previous level restored at the end. The Pi writes the messages it receives, with its
  own receive time, to `netconsole.log` in the run directory. netconsole sends from the
  kernel's printk path without SSH or a user process, so it can carry messages that the SSH
  stream loses. The summary shows, under each reset, the last 20 netconsole lines before it.
- **Remoteproc dumps:** when the kernel log shows `crash detected in`, the run copies every
  `/sys/class/devcoredump/devcd*/data` on the laptop to the run directory at once. The board
  resets about 2 s after such a crash, so this is best effort; the summary says per crash
  whether a dump was saved and its size. Dumps are firmware memory and stay on the Pi; they are
  never committed or posted.

## Tests

Tests run in their numbered order.

1. **Unattended.** Unit tests (`load/test_load_test.py`, made-up data, no SSH): parsing samples,
   detecting a reset from a stream that stops and a new boot ID, the `--uptime` wait and the
   repeat summary, choosing the `--freq`,
   `--floor` and `--cap` values for a policy from its available frequencies, the sweep summary, decoding PMIC PON log bytes
   (including a log that wraps between its two SDAMs), choosing and restoring the `--idle wfi`
   states for all CPUs or an `--idle-cpus` list, the `--latency` holder, reading the domain
   idle state counts and the watchdog boot status, the domain state names and a reading whose
   names differ, the `--freq min` values, the domain entries per second (including a phase
   cut short by a reset), the netconsole configfs settings and the netconsole lines shown
   before a reset, the trigger for copying remoteproc dumps, decoding a TZ log header and ring buffer
   (including an encrypted or zero log and a pointer of 0) and the lines shown after a reset,
   and the summary.
2. **Unattended.** On AC: `run` with all phases at 30 minutes. The summary gives, per phase,
   the highest clocks reached, the highest temperatures, the lowest battery voltage and the
   highest power, and any reset with its last 10 samples, last 50 kernel log lines and the PMIC
   reasons read after it.
3. **Unattended.** On AC, with `--freq max`: the CPU sustained and CPU bursts phases at 30
   minutes. The summary shows the fixed frequency of each policy and any time a policy left it.
4. **Unattended.** Tests 2 and 3 again on the newest kernel built from a branch, booted once
   with `grub-reboot` and removed afterwards; the summary names the kernel release.
5. **Unattended.** On AC, on the released kernel: `sweep --phase bursts --minutes 10` with
   floors at each policy's lowest frequency, about 1.0, 1.6, 2.2 and 2.8 GHz, and `max`; then
   `run --phase bursts --minutes 10 --cap 2200000` with no floor (the community image's cap).
   The summary says the lowest floor with no reset and whether the cap alone stops the resets.
6. **Unattended.** On AC, on the released kernel, bursts for 30 minutes, three times each:
   default limits with `--uptime 120`; default limits with `--uptime 3600`; `--cap 2200000`
   with `--uptime 120`. The summary says whether resets follow the time since boot, the cap,
   both or neither.
7. **Unattended.** On AC, on the released kernel: `repeat --times 3 --phase bursts --minutes 30
   --uptime 120 --idle wfi`. The summary says whether resets stop with only WFI, against
   test 6's default limits with `--uptime 120` (3 of 3 runs reset).
8. **Unattended.** On AC, on the released kernel: `repeat --times 3 --phase bursts --minutes 30
   --uptime 120 --latency 5000`. The summary shows SS3 entries stay at 0 while CL5 and
   `cpu-sleep-0` are entered, and says whether resets stop, against 3 of 3 at default.
9. **Unattended.** Only if test 8 still resets: the same with `--latency 1500` (no CL5), and
   if that resets too, test 8's run with `--idle wfi --idle-cpus L` once per cpufreq policy,
   where L is every CPU except that policy's, so `cpu-sleep-0` stays enabled on one policy at
   a time.
10. **Unattended.** On the released kernel with variant A: `repeat --times 3 --phase bursts
   --minutes 30 --uptime 120`. The summary shows CL4 entries on every cluster and no CL5 or SS3
   entries, and says whether resets stop, against 3 of 3 at default (test 6).
11. **Unattended.** The same with variant B. The summary shows CL4 and CL5 entries per cluster
   and says whether resets stop. The original device tree blob is then put back.
12. **Unattended.** Variant D: test 10's `repeat`. The summary says whether resets stop with
   `local-timer-stop`, against 3 of 3 for variant A.
13. **Unattended.** Variant C: test 10's `repeat`. The summary gives CL4 entries per second per
   cluster against test 10's, and says whether resets stop.
14. **Unattended.** Only if test 13 has no reset: variant A with `--freq min` added to test 10's
   `repeat`. The summary says whether resets remain at the lowest clocks.
15. **Unattended.** Only if test 13 resets: test 10's `repeat` on the remoteproc variants, cdsp,
   adsp and soccp in that order, stopping at the first that has no reset. The summary names
   the remoteproc disabled and whether resets stop.
16. **Unattended.** Variant A with `--freq max` added to test 10's `repeat`. The summary says
   whether resets stop with the clocks fixed, against 3 of 3 for variant A.
17. **Unattended.** Variant E: test 10's `repeat`, with the TZ log read. The summary gives the
   CL5 and SS3 entries per cluster and per second, says whether resets stop against 3 of 3 for
   the released device tree (test 6), and shows the TZ log result of the first read.
18. **Unattended.** Only if test 17 has no reset: variant E with all phases at 30 minutes (test
   2's run). The summary says whether the laptop runs every phase without a reset.
19. **Unattended.** Only if no reset of tests 17 and 18 gave a TZ log after a reset: variant A,
   `repeat --times 2 --phase bursts --minutes 30 --uptime 120`, with the TZ log read. The summary
   says whether the area survived each reset and shows the log of the boot that reset. The
   original device tree blob is then put back.
20. **Owner.** On battery (charger unplugged, battery above 60 %): the run of test 2. The Pi
   cannot disconnect the charger, so the owner unplugs it before the run and plugs it back
   afterwards.
21. **Owner.** On the released device tree, with a USB-C display connected: `run --phase idle
   --minutes 10 --latency 1500`, during which the owner turns the display plug over 10 times,
   about 30 s apart; then the same run without `--latency`. The Pi cannot turn a plug over, so
   the owner does it, in the same session as test 20. The summary gives the resets in each run.

## Not in this test

USB-C plug events (#10) keep their own issue; test 21 only checks whether cluster states are
part of them, and #10 gets a note with the result.

Linux runs at EL1 under Qualcomm's hypervisor, which Windows replaces with Hyper-V. If tests
12 to 19 leave the resets unexplained, booting Linux at EL2 is the next step; it changes how the
laptop boots and gets its own spec.
