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
| `load-test.py run [--phase P] [--minutes N] [--freq F] [--cmdline ARGS] [--dtb PATH] [--note TEXT]` | Run the phases (all by default) and write the run directory; `--note` goes into `events.log` (such as how the bench is powered); `--freq` holds the CPU clocks fixed (see Fixed frequency) |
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
cluster state and a running cdsp, and the entry rate alone does not cause them. One question
follows for the load test: whether disabling the cdsp also stops the resets on the released
device tree (CL5 and SS3), which would make it a workaround for daily use.

- Variant E is the released device tree with the cdsp remoteproc node's `status = "disabled"`,
  built and installed as the other variants are. The summary notes that the cdsp did not start
  (no `remoteproc` for it in the kernel log).

## Kernel settings per test

A test of a kernel parameter or a device tree runs with that setting on every boot of the run,
and the run records what each boot had.

- `--cmdline "ARGS"`: before the first run the load test writes ARGS to a GRUB drop-in on the
  laptop (`/etc/default/grub.d/a14-load.cfg`, appending to `GRUB_CMDLINE_LINUX_DEFAULT`), runs
  `update-grub`, reboots, and checks that `/proc/cmdline` contains ARGS and that each parameter
  reads back in `/sys/module`. When the test ends it removes the drop-in and runs `update-grub`
  again. The summary gives the command line of every boot.
- `--dtb PATH`: a device tree blob on the laptop. Before the first run the load test installs
  it as `/boot/dtb-<release>` of the running kernel (the original kept as `.orig` once; the
  laptop must already run the kernel the test boots, since GRUB boots its default), and then
  reboots whether or not the uptime asks for it, so no run starts on the boot of the previous
  tree. At the end it puts the original back for the release it installed for. The summary
  names the blob and its sha256.
- **Boot record.** At the start and after every reset or reboot the run records the sha256 of
  the device tree the kernel booted and the `/sys/module` values of every `--cmdline` parameter
  and of `cpuidle.governor`. The tree's hash is taken over `/sys/firmware/devicetree/base` with
  `/chosen` left out, because the boot loader writes per-boot values (initrd address, random
  seed) there. A run (one of a `repeat`) during which any boot's tree hash or parameters differ
  from the first boot after the `--dtb` or `--cmdline` reboot is not counted, and the summary
  says which boot differed and how.

## Domain readings

The summary gives, per power domain and phase:

- **Requests and completions.** Per state, the requests (genpd's `usage` plus `rejected`), the
  completions (`usage`, which leaves the refused ones out) and the refusals, each per second.
- **Time share.** Per state, the share of the counted time the domain spent in it, from the
  state's time counter.
- **States entered.** One line saying which of `cluster-cl4`, `cluster-cl5`, `cluster-ss1` and
  `cluster-ss3` the tree lists and whether each was entered in the run.
- **Firmware sleep counters.** The count and accumulated duration of each counter under
  `/sys/kernel/debug/qcom_stats`, read with the domain readings.

## Resets from the USB log

- **USB drop.** The load test follows the Pi's kernel log for the laptop's USB host: the first
  `dwc2` enumeration line after 40 s without one marks the start of a laptop boot cycle, and
  its time is the USB drop. Every reset shows the time of the last sample and of the USB drop,
  and the delay between them.
- **Resets from boot cycles.** Every boot cycle in the Pi's USB log during a run that is not a
  reboot the run asked for is a reset, including ones the SSH check missed because the laptop
  reset again before it answered; the summary lists those.
- **Reset rate.** The summary gives the resets in the bursts against the seconds of bursts run
  (each run's bursts up to the last sample before its reset, or the whole phase), as "one reset
  per N s of bursts", per run and for the whole `repeat`.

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
   before a reset, the trigger for copying remoteproc dumps, and the summary.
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
17. **Unattended.** Variant E: test 10's `repeat`. The summary gives the CL5 and SS3 entries
   per cluster and per second, and says whether resets stop against 3 of 3 for the released
   device tree (test 6).
18. **Unattended.** Only if test 17 has no reset: variant E with all phases at 30 minutes (test
   2's run). The summary says whether the laptop runs every phase without a reset. The
   original device tree blob is then put back.
19. **Owner.** On battery (charger unplugged, battery above 60 %): the run of test 2. The Pi
   cannot disconnect the charger, so the owner unplugs it before the run and plugs it back
   afterwards.
20. **Owner.** On the released device tree, with a USB-C display connected: `run --phase idle
   --minutes 10 --latency 1500`, during which the owner turns the display plug over 10 times,
   about 30 s apart; then the same run without `--latency`. The Pi cannot turn a plug over, so
   the owner does it, in the same session as test 19. The summary gives the resets in each run.

## Not in this test

USB-C plug events (#10) keep their own issue; test 20 only checks whether cluster states are
part of them, and #10 gets a note with the result.

Linux runs at EL1 under Qualcomm's hypervisor, which Windows replaces with Hyper-V. If tests
12 to 18 leave the resets unexplained, booting Linux at EL2 is the next step; it changes how the
laptop boots and gets its own spec.
