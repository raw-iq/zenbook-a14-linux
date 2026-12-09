# Cluster idle fix for the Zenbook A14

The A14 resets without warning under load on Linux (issue #12) whenever its CPU clusters may
power down. Turning cluster and system idle states off stops the resets but costs the idle power
that Windows gets from the same states on the same firmware. This spec finds a kernel change
that stops the resets with Linux's power management no worse than Windows' on the same
laptop: the cluster and system idle states Windows enters at idle (CL4 and CL5 on every
cluster, SS1 on the system domain) enabled, entered and resided in at least as much as on
Windows, and SS3 (DRIPS) entered in suspend, as Windows keeps it for standby. Each lead is a kernel
patch behind a switch, tested on the bench with the load test (specs/LOAD.md). The spec is
revised after each result until one lead, or a combination, passes the acceptance runs; the
change that passes then becomes part of the A14 kernel on `main`.

## Findings so far

From LOAD tests 6 to 19 and the idle-state research:

- Every reset reads in the PMIC log as a PS_HOLD hard reset with no PMIC fault, and the
  watchdog boot status reads 0. Every reboot the load test asked for reads the same, so the
  reading only rules out faults the PMIC detects (undervoltage, overtemperature, its own
  watchdog, the power key); the boot status has never read nonzero and may not survive a hard
  reset. The samples stop first, and the Pi sees the laptop's USB host drop 6 to 7 s later in
  about 60 % of the resets and 20 to 22 s later in most of the rest (the review's count over 64
  resets); in the 6 s class netconsole shows TZ force-stopping soccp and the cdsp and adsp
  crashing, in the 21 s class nothing arrives. The kernel log and pstore show nothing.
- Resets need a cluster or system state. With CPU-only idle (`--latency 1500`) or WFI only,
  no run reset. CL4 alone (variant A), CL4 with CL5 (variant B), and the released CL5 with SS3
  all reset, in 1 to 3 of 3 runs, from 27 s to about 20 minutes into the bursts.
- The reset rate follows the number of power-downs within a configuration: with lead 1's
  vetoes (test 4 and the combination) cluster entries fell to a quarter to a third, and the
  runs had 4 resets in 5,344 s of bursts against 47 in 15,758 s for all other runs on the
  cluster-fix builds (one per 1,336 s against one per 335 s; about 0.004 by chance). Across
  states it does not: CL4 alone at 6,000 to 20,000 entries a second resets at a pace similar to
  CL5 at 23 to 35. Windows logs 100 to 230 cluster-state entries a second per cluster, but half
  or more of those intervals are shorter than the wake latency, so its completed power-downs are
  1.5 to 3 times fewer.
- `local-timer-stop` on the CPU state, a CL4 minimum residency of 20000 us, and fixed maximum
  clocks each still reset.
- With the cdsp kept from starting, CL4 alone had no reset in 3 runs, but the released CL5 and
  SS3 still reset in 3 of 3. In some resets with the cdsp running, TZ force-stopped soccp,
  then the cdsp and adsp, about 2 s before the reset; without the cdsp no subsystem crash
  appeared.
- Reading TZ's diagnostic area through `/dev/mem` resets the laptop the same way, before the
  first word is returned. An access that TZ forbids is one way to get this reset.
- Linux and Windows run the same soccp, adsp and cdsp images. Neither OS holds a rail, clock
  or bus vote for the cdsp after its start-up handover. Windows sends AOSS a `pwr_state`
  message per subsystem that Linux never sends.
- Windows idles the system in SS1 (`0x02000154`): in the 6.5-minute lead 6 trace it entered
  DRIPS (`0x0200c354`, the device tree's SS3) 0 times, while Linux requested SS3 at runtime.
  The kernel events 83 and 84 for DRIPS with veto reason 5 alternate 17,038 times each, a set
  and a clear, not that many refusals; which is which is not decoded. The earlier Windows boot
  had 1,759 DRIPS entries in 7 hours, and the display state was not recorded in either trace.
- Linux starts at EL2 on every boot (`CPU: All CPU(s) started at EL2`, KVM available), through
  the normal GRUB path; there is no hypervisor below it (see Results, lead 5).
- Qualcomm's own kernel for this SoC uses the same idle-state values as upstream, but adds a
  cluster governor that vetoes a cluster power-down on a pending IPI, a predicted short stay
  (from recent cluster residencies) or a CPU latency limit. Upstream's genpd governor checks
  only the next timer.

## Target configuration

- **Device tree:** the released A14 device tree with a `cluster_cl4` domain idle state
  (`arm,psci-suspend-param = <0x01000044>`, entry latency 350 us, exit latency 500 us, minimum
  residency 2500 us) added to each cluster domain's `domain-idle-states` before CL5, and on the
  system domain SS1 (`0x02000154`, entry and exit latency 100 us, minimum residency 7500 us,
  from the firmware's `_LPI`) for runtime idle. These are the states Windows enters at idle.
  SS3 (DRIPS, `0x0200c354`) stays for suspend only, as on Windows; until a change keeps it out
  of runtime idle while suspend still uses it, the system domain has SS1 alone. Patches 0018
  (CL4) and 0025 (SS1) carry this in the A14 device tree; the device tree variants of patches
  0024, 0026 and 0027 include it.
- **No workaround settings** in any run that counts: no `--latency`, `--idle`, `--freq`,
  `--floor` or `--cap`, no disabled remoteproc, no disabled idle state.

## Test kernel

- The branch `cluster-fix` adds patches to `kernel/patches/series`: the device tree patch,
  then one patch per lead. The kernel build workflow (specs/KERNEL-BUILD.md) builds it.
- Each lead's patch is off unless its kernel parameter turns it on, so one build tests every
  lead and their combinations, and a reset boots back into the same kernel with the same
  settings. Each patch says what it changes in its commit message and refers to nothing outside
  this repository.
- Every parameter is a module or core parameter that can be given on the kernel command line,
  and reads back from `/sys/module/<name>/parameters/`. An early parameter that has no
  `/sys/module` entry (such as `kvm-arm.mode`) is checked on `/proc/cmdline` only, and the
  summary says so.
- The kernel is installed as specs/KERNEL-BUILD.md describes and booted once with
  `grub-reboot`. Once it reaches SSH with the expected release, it is made the GRUB default for
  the test, so a reset boots it again; the previous default is restored when the tests end. If
  it does not boot, the Pi chooses the previous entry from the GRUB menu through its keyboard.

## Load test additions

- `--cmdline "ARGS"`: before the first run, the load test writes ARGS to a GRUB drop-in on the
  laptop (`/etc/default/grub.d/a14-load.cfg`, appending to `GRUB_CMDLINE_LINUX_DEFAULT`), runs
  `update-grub`, reboots, and checks that `/proc/cmdline` contains ARGS and that each
  parameter reads back. When the test ends it removes the drop-in and runs `update-grub` again.
  The summary gives the command line of every boot.
- The summary also gives, per domain and phase, the vetoes the lead counted (see each lead),
  next to the entries per second, and states whether CL4, CL5 and SS3 were each entered. It
  counts the AOSS `pwr_state` messages each boot sent (lead 3) and shows every error in full,
  and gives each late start (lead 4) with its uptime and reason.
- `--dtb PATH`: a device tree blob on the laptop. Before the first run the load test installs
  it as `/boot/dtb-<release>` of the running kernel (the original kept as `.orig` once; the
  laptop must already run the kernel the test boots, since GRUB boots its default), and
  then reboots whether or not the uptime asks for it, so no run starts on the boot of the
  previous tree. At the end it puts the original back for the release it installed for. The
  summary names the blob and its sha256.
- **The tree and parameters of every boot.** At the start and after every reset or reboot the
  run records the sha256 of the device tree the kernel booted and the `/sys/module` values of
  every `--cmdline` parameter and of `cpuidle.governor`, `cpuidle_psci_domain.veto` and the
  `qcom_q6v5_pas` lead parameters. The tree's hash is taken over
  `/sys/firmware/devicetree/base` with `/chosen` left out, because the boot loader writes
  per-boot values (initrd address, random seed) there and `/sys/firmware/fdt` changes with
  them. A run (one of a `repeat`) during which any boot's tree hash or parameters differ from
  the first boot after the `--dtb` or `--cmdline` reboot is not counted, and the summary says
  which boot differed and how.
- **USB drop.** The load test follows the Pi's kernel log for the laptop's USB host: the first
  `dwc2` enumeration line after 40 s without one marks the start of a laptop boot cycle, and
  its time is the USB drop. Every reset shows the time of the last sample and of the USB drop,
  and the delay between them.
- **Resets from boot cycles.** Every boot cycle in the Pi's USB log during a run that is not a
  reboot the run asked for is a reset, including ones the SSH check missed because the laptop
  reset again before it answered; the summary lists those.
- **Requests and completions.** Each domain line gives, per state, the requests (genpd's
  `usage` plus `rejected`), the completions (`usage`, which already leaves the refused ones
  out) and the refusals, each per second.
- **Reset rate.** The summary gives the resets in the bursts against the seconds of bursts run
  (each run's bursts up to the last sample before its reset, or the whole phase), as "one reset
  per N s of bursts", per run and for the whole `repeat`. Leads are compared by this rate as
  well as by runs with a reset.

## Leads

Tried in this order; each is screened alone first.

1. **Cluster governor checks** (`cpuidle_psci_domain.veto=1`, with `veto_bias_us`, default
   10000, and `veto_history`, default 5, at most 16). Before a cluster or system domain powers
   down in the runtime idle path (the genpd CPU governor's `power_down_ok`, after its own
   checks; system suspend does not use it), the power-down is refused when:
   - any CPU of the domain has a call-function IPI queued, a task queued or a wakeup pending
     (the GIC driver has no query for another CPU's pending SGIs, so the scheduler's per-CPU
     state stands in for it);
   - the mean of the domain's last `veto_history` idle residencies, leaving out any older than
     40 ms and needing at least two, is below the chosen state's minimum residency;
   - the domain last powered on less than `veto_bias_us` ago.
   Each refusal is counted per reason and per domain in debugfs
   (`/sys/kernel/debug/cpuidle_psci_domain/vetoes`). The domain then idles at the CPU state
   only; it is not kept out of a state for longer than the one idle period.
2. **cdsp votes kept after handover** (`qcom_q6v5_pas.keep_proxy=cdsp`): the cdsp's proxy
   votes (its power domains at the levels the driver sets, the `xo` clock, the interconnect
   path) are not dropped at handover and are released only when the cdsp stops.
3. **AOSS `pwr_state`** (`qcom_q6v5_pas.pwr_state=1`): next to the `load_state` message, the
   driver sends `{class: image, res: pwr_state, name: <name>, val: on}` after a subsystem
   starts and `val: off` before it stops, for every subsystem that has a `load_state` name.
   An error reply from AOSS is logged, and the summary shows it.
4. **cdsp started late** (`qcom_q6v5_pas.late_boot=cdsp`): the cdsp does not start at boot. The
   load test starts it through `/sys/class/remoteproc/<cdsp>/state` once every interconnect,
   clock and power-domain provider with a `sync_state` reads 1 in its `state_synced` file, or
   at uptime 90 s if that never happens, and records which and the providers still pending.
   The kernel log cannot tell this: it prints `sync_state() pending` at a timeout and nothing
   when the state syncs later.

5. **Linux at EL2** (see Lead 5): run only after leads 2 to 4 and the combinations Results names
   have failed.
6. **Windows power-down sequence** (see Lead 6): what Windows does around a cluster and system
   power-down that Linux does not.
7. **Memory and SMMU setup** (see Lead 7): an access that Linux allows or sets up differently
   from Windows, which TZ answers with a reset.

A lead that needs an interface the kernel does not offer is reported with what is missing; the
spec is then revised rather than the lead built differently.

## Lead 5

Lead 5 assumed that Linux runs at EL1 under Qualcomm's hypervisor (Gunyah), which Windows
replaces with Hyper-V through Secure Launch. Results shows that every boot of the A14 already
starts Linux at EL2, so the lead tested the slbounce boot path, not the hypervisor. The owner has approved this boot change;
it runs only once leads 1 to 4 and the combinations named in Results have failed.

- **slbounce:** [slbounce](https://github.com/TravMurav/slbounce) is a UEFI driver that uses
  the firmware's Secure Launch to start the OS at EL2 instead of under the hypervisor. It is
  fetched only from its upstream repository and built on the lab computer with its own
  Makefile (never on the laptop). It switches only when the device tree installed for the
  kernel has the GPU's `zap-shader` node disabled.
- **tcblaunch.exe:** slbounce needs Windows' Secure Launch binary. The laptop's own copy
  (`Windows/System32/tcblaunch.exe`, 10.0.28000.3501) is used, copied from the Windows
  partition (`OS`, NTFS, mounted read-only for the copy) to the root of the EFI system
  partition, where slbounce looks for it. Its author reports that versions newer than
  10.0.26100.1742 lack error handling it relies on; if slbounce fails with this copy, the lead
  stops and is reported, and no other copy is fetched. The file is Microsoft's: it is never
  committed, published or copied off the laptop.
- **Loader:** one GRUB menu entry of its own (an `/etc/grub.d` script) chainloads
  systemd-boot from the EFI system partition. systemd-boot is the `systemd-bootaa64.efi`
  binary from Ubuntu's `systemd-boot-efi` package, unpacked on the lab computer, not installed
  with `bootctl`. systemd-boot loads slbounce from its drivers folder
  (`/EFI/systemd/drivers/slbounceaa64.efi`) and boots one entry: the test kernel (an EFI zboot
  image), its initramfs and the EL2 device tree, copied to the EFI system partition, with the
  test kernel's normal command line. No UEFI boot entry is added and no non-volatile UEFI
  variable is written: there is no `bootctl install`, no `random-seed` file, no `@saved`
  default and no `efibootmgr`. systemd-boot sets only its volatile status variables, which a
  reset clears.
- **EL2 device tree:** the kernel has no Glymur EL2 overlay. A patch adds
  `glymur-asus-zenbook-a14-el2.dtb`, the A14 device tree with an overlay that adds a disabled
  `zap-shader` node to the GPU (at EL2 Linux cannot load the zap shader, and slbounce checks
  for it). The Glymur device tree already has what `x1-el2.dtso` adds for X1: the PCIe SMMU
  enabled with `iommu-map` and `msi-map` on the PCIe controllers, `iommus` on the adsp and
  cdsp, one watchdog (the APSS one), and the video codec disabled.
- **First boot:** the EL2 entry is booted once with `grub-reboot`, so a boot that fails or
  resets falls back to the normal entry. A boot that stops at a menu or prompt is recovered with
  the Pi keyboard at GRUB, as for lead 3. The GRUB default stays on the normal test entry until
  the EL2 boot reaches SSH with `uname -r` the test release and the kernel log showing `CPU: All
  CPU(s) started at EL2`; only then does the EL2 entry become the default for the test.
- **Nothing writes firmware:** no capsule, flash or firmware setting changes. The EFI system
  partition gains `tcblaunch.exe`, the systemd-boot files and the kernel files, and GRUB its
  entry; all are removed when the tests end.
- **Tests:** test 2's checks on the EL2 boot first (states listed and entered, parameters off,
  the kernel at EL2), then test 7's `repeat` with no other lead.

## Lead 6

Linux on the A14 runs at EL2, as Windows' Hyper-V does, so both reach TZ by the same route, and
the resets do not come from a hypervisor. Windows enters the same cluster and system states
without a reset. Qualcomm's platform extension (PEP) on Windows sends messages to AOSS, RPMh and
other blocks around coordinated idle states; a step Linux leaves out, or orders differently,
could leave a block powered down that something then touches.

- **Windows trace:** the laptop boots Windows once (the Pi keyboard picks Windows Boot Manager
  from the firmware's boot menu or GRUB, as for the earlier Windows trace), and the trace runs
  over SSH. It lists the registered ETW providers whose names or GUIDs belong to Qualcomm or to
  the drivers of the PEP, AOSS/QMP, RPMh, SMMU and the subsystems, and records them together
  with the WPR Power profile through 2 minutes idle, 2 minutes of bursts and 2 minutes idle.
  Events are decoded with `tracerpt`; WPP events that need format files are decoded where the
  driver packages' PDBs allow and listed by provider and ID where not.
- **Linux trace:** the same 6 minutes on the target configuration, with ftrace recording
  `power:cpu_idle`, the genpd and PSCI domain events the kernel has, `rpmh:rpmh_send_msg`,
  `rpmh:rpmh_tx_done` and the AOSS QMP messages, to a file on the laptop copied to the Pi.
- **Comparison:** for each OS, the events within 5 ms before and after each cluster or system
  state entry and exit (Windows: coordinated idle opcodes 63 and 64; Linux: the last CPU of a
  cluster entering `cpu-sleep-0` with the domain state), in order, grouped into the sequences
  that repeat. The result lists each message or resource change Windows makes around a
  power-down that Linux does not, with its target and values.
- Windows traces and decoded Windows events stay under the gitignored work directory; the
  spec and PR quote only the sequence summary. The laptop boots Linux again afterwards.
- A difference found here becomes a new lead: a kernel patch behind a parameter, as leads 1 to
  4, screened with test 3's `repeat`.

## Lead 7

TZ resets the chip on access violations (XPU) and bus errors, and reading TZ's own area from
Linux causes the same reset. Without a hypervisor, Linux sets up which memory is in use and the
SMMU stream mappings of its devices itself; Windows takes the same from the firmware's ACPI
tables. A region Linux uses that the firmware reserves, or a device left with a mapping
Windows never gives it, may only be touched around a power-down (a cache flush, a retention
save, a wake-up DMA).

- **Memory map:** on Linux, the UEFI memory map (boot with `efi=debug`, read from the kernel
  log), the device tree's `reserved-memory` nodes and `/proc/iomem`; on Windows, the memory
  map Windows reports (from the firmware's UEFI map as seen by Windows, for example through the
  `RAMMap` view or the boot log). The result lists every region the firmware marks reserved or
  runtime that Linux treats as usable RAM, and every carve-out the device tree has that the
  firmware does not mark.
- **SMMU mappings:** the device tree's `iommus` and `iommu-map` stream IDs against the ACPI
  IORT table and the `_DSD` data in the BIOS 316 tables already extracted, per device. The
  result lists the devices whose stream IDs or presence differ.
- **Device bisection:** device-tree variants of the target configuration, each disabling one
  group of DMA-capable devices the load test does not need: the GPU; the cameras; audio
  (SoundWire, the adsp's audio graph); the NPU and fastrpc; the video codec; the PCIe Wi-Fi.
  The USB port the Pi uses, the display and the storage stay. Each variant runs test 3's
  `repeat`; a group whose variant has no reset in 3 runs is split further, one device at a time.
- A region or device found here becomes a new lead: the device tree or driver change that
  matches Windows, screened with test 3's `repeat`.

## Review enquiries

An independent review of this work listed lines of enquiry; the owner wants them exhausted, in
the review's order, before any other lead. Each is a lead from 13 on, compared by the reset
rate per second of bursts as well as by runs with a reset. Device tree variants and parameters
come from patches 0029 (device tree variants) and 0030 (`pwr_state_names`), built once; runs
on a variant use `--dtb`.

13. **A deliberate `qcom_wdt` bite.** systemd pets the APSS watchdog (30 s). On an idle laptop
    during `run --phase idle --minutes 5`, systemd's petting is turned off (`RuntimeWatchdogUSec`
    set to 0 over D-Bus, which closes the device and stops the watchdog), and a script opens
    `/dev/watchdog0`, sets 30 s, pets once and closes it without the magic character, so the
    watchdog keeps counting with nobody petting. The run records the last sample, the USB drop
    and the PMIC reading after the bite, the signature to compare the two reset classes with.
    Then, approved by the owner while they are at the laptop, test 3's `repeat` on the SS1
    target with `modprobe.blacklist=qcom_wdt` (checked on `/proc/cmdline`, and `lsmod` shows no
    `qcom_wdt` on each boot): if the 20 s class still resets at about 21 s, the APSS watchdog is
    not behind it; if the laptop hangs instead, the run stops at once so the owner can press the
    power button, and the camera shows the frozen screen.
14. **Lead 1 at stronger settings** (`cpuidle_psci_domain.veto=1
    cpuidle_psci_domain.veto_bias_us=100000`), 10 runs of 30-minute bursts: does the reset
    rate keep falling with the entry count?
15. **System state against reset rate** on one build: the SS1 target, the same tree with SS3
    (`-ss3`) and with no system state (`-nosystem`), 5 runs each.
16. **No SCMI performance requests:** `cpufreq.off=1`, 3 runs; then `--freq max`, 3 runs, both
    on the SS1 target.
17. **Subsystems off:** LOAD test 15 again (CL4 alone, no cdsp: `-cl4-nocdsp`); then no cdsp
    with CL5 alone (`-cl5-nocdsp`) and with CL4 and CL5 but no system state
    (`-nosystem-nocdsp`); then cdsp and adsp both off (`-nocdsp-noadsp`), 3 runs each.
18. **Firmware counters:** the domain readings add `/sys/kernel/debug/qcom_stats` (the
    subsystem and system sleep counters the firmware keeps), compared with genpd in one idle
    and one burst run.
19. **System state only above CL5:** genpd already refuses to power a parent domain off
    unless every child chose its deepest state (`genpd_power_off`, "The children must be in
    their deepest (powered-off) states"), so the system domain powers off only when every
    cluster chose CL5, as the firmware's `_LPI` asks. No change to test; the system domain's
    refusals come from the firmware refusing the request (OS-initiated mode, another CPU
    waking), which lead 18's counters can show.
20. **`pwr_state` for one subsystem at a time** (`qcom_q6v5_pas.pwr_state_names=<name>`): the
    cdsp, then the adsp, each first booted once to see whether the boot stays up, then 3 runs
    if it does.
21. **Resets early in a boot:** from the older run directories, whether any reset in the first
    minute of a boot came with cluster states blocked; if none, a boot with cluster states
    blocked for its first 2 minutes.
22. **Boot settings:** one screening run without `clk_ignore_unused pd_ignore_unused
    regulator_ignore_unused`, if the laptop boots without them.
23. **The firmware's own numbers** (`-fwlpi`): C4 residency 600 us and wake latency 500 us, CL5
    residency 7000 us and wake latency 600 us on cluster 0 and 4000 us on clusters 1 and 2, as
    `_LPI` gives them; 3 runs.
24. **Negative control on a cluster-fix build:** `--latency 1500` (CPU idle only) on the SS1
    target, 3 runs; no reset expected.
25. **Windows reruns:** three 30-minute runs of a native all-core load with a real sleep in the
    off half, starting 2 minutes after boot, with AC, power mode and display state logged and
    Kernel-Processor-Power events 83 and 84 decoded from the manifest.

## Lead 26

No log names what triggers TZ's forced stop, and the PMIC reading is the same for every reset.
Lead 26 asks the boot firmware for the cause. The device tree gives `qcom_scm` the download
mode cookie (`qcom,dload-mode`), and the driver sets it from `qcom_scm.download_mode` (`off`,
`full`, `mini`), on the command line or through `/sys/module/qcom_scm/parameters/`. With the
cookie set, an abnormal reset should enter the firmware's crash dump mode (the firmware
capsule carries `XblRamdump.elf`) instead of booting; a clean reboot clears the cookie on the
way down. The laptop has two partitions the firmware may write on such a reset, `logdump`
(512 MB) and `LogFs` (16 MB); both read all zeros before this lead.

- **Bite with the cookie set:** on an idle laptop, `full` is written to the parameter and read
  back, then lead 13's deliberate `qcom_wdt` bite follows, which takes TZ's forced-stop path.
  Recorded: the USB drop and whether the Pi's gadget is enumerated again (a laptop held in dump
  mode does not enumerate it), a camera frame of the screen every 5 s for 3 minutes, and after
  the next boot the PMIC reading and the count of nonzero bytes in `logdump` and `LogFs`. A
  partition that changed is copied to the Pi; the bytes are never committed or posted. If
  `full` changes nothing, the bite is repeated once with `mini`.
- **A real reset with the cookie set:** only if the bite showed dump mode on the screen or
  wrote a partition. Test 3's `repeat` on the SS1 target with `--cmdline
  "qcom_scm.download_mode=<the value that worked>"`, stopped at its first reset, with the same
  recordings. The result is what the screen or the partition says about the cause, per delay
  class if both occur.
- **Owner.** A laptop held in dump mode may leave it only by a long press of the power button,
  which the Pi cannot give, so both steps run with the owner at the laptop.
- If dump mode offers the memory over USB, collecting it is a later step with its own
  revision: it needs a USB host on one of the laptop's USB-C ports.

## Lead 27

The TZ log (specs/LOAD.md, "TZ log") is the one record that may name what triggers a forced
stop. Every read of it so far reset the laptop with no output, but the reader read the area
microseconds after printing the pointer, so a line still on its way to the Pi was lost with the
reset: which of the two reads resets the laptop is not known. Lead 27 finds out whether the log
can be read at all, and in what form.

- **Firmware files (no laptop):** from the firmware capsule's images already unpacked in the
  work directory, the value of the devcfg keys `OEM_log_encr_enable` and
  `OEM_tz_num_of_diag_log_chunks_to_encr`, the SCM calls in the QTEE image that register or
  return a log buffer (service and command IDs, arguments), and where the image places the diag
  area. From the Windows driver files already copied, whether any driver reads the TZ log
  (the `tzdbg` layout, the IMEM word, or those SCM calls) and its call sequence. The result
  says whether the log is encrypted on this firmware and which accesses the firmware offers.
- **Staged read:** `--tzlog` reads in stages. The reader on the laptop prints one JSON line per
  stage, appends it to a file with `fsync`, and reads the next stage only after the Pi has
  acknowledged the line on the reader's standard input. The stages: the pointer word at
  `0x14680720` alone; the address it holds classified against `/proc/iomem` and the device
  tree's `reserved-memory` (System RAM, a carve-out and its name, or neither), with no memory
  read; the first word of the area; the rest of the `tzdbg_t` header; then the ring buffer one
  page at a time. A reset is attributed to the stage whose line the Pi did not receive, and the
  summary names it with its address. The run is on an idle laptop, as LOAD's TZ log section asks.
  If the firmware files show the area inside memory TZ owns, the stages after the
  classification are not run.
- **If the whole area reads:** the summary says whether it decodes as text or reads as
  encrypted, and one screening `repeat` on the SS1 target with `--tzlog` reads it after each
  `TZ force stop` line on netconsole, while the kernel still runs, and after each reset.

## Lead 28

Linux cannot read the TZ log in place (lead 27), but QTEE copies it out at start-up: before it
clears the diag area, it copies the old `0x4000` bytes to a buffer whose address the OS left at
IMEM `0x146807b0`, if `0x146807b8` holds `HLOS` (`0x534f4c48`) and the address passes a range
check. Lead 28 uses that copy to get the log of the boot that reset. Even if the ring buffer
holds no text on this laptop, the header has per-CPU reset type and count and the PSCI and
power-collapse entry and exit counters.

- **Firmware files (no laptop):** from the QTEE image, the range check on the buffer address
  (which addresses pass), where in start-up the copy runs and whether it is behind any other
  condition, whether QTEE clears the two words afterwards, and what decides that the area is
  kept instead of cleared. If no address that Linux can keep passes the check, that is
  reported and the owner decides whether the run on the laptop follows.
- **Buffer:** `0x4000` bytes of RAM that pass the check, kept out of Linux's use by a
  `reserved-memory` node with `no-map` in a device tree variant (built beside the normal one,
  booted with `--dtb`), at an address the UEFI memory map of lead 7 shows as conventional
  memory that the boot leaves alone. Before the first use the buffer is filled with a pattern
  and read back after a clean reboot, which shows whether the boot firmware and loader leave
  it alone.
- **Load test:** `--tzlog copy ADDRESS` arms the copy at the start of the run and after every
  boot: it writes ADDRESS and `HLOS` to the two IMEM words through `/dev/mem`, in stages
  acknowledged by the Pi as lead 27's reads are, so a reset is attributed to the write it came
  in. After every reset or reboot it reads the buffer (the `tzdbg_t` magic `0x747a6461` says a
  copy arrived), saves it on the Pi as the TZ log of the boot before, decodes it as before, and
  fills the buffer with the pattern again. The bytes stay on the Pi.
- **Steps, each only if the one before gave a copy:** a clean reboot with the copy armed; lead
  13's deliberate `qcom_wdt` bite with the copy armed; then test 3's `repeat` on the SS1 target
  with the copy armed, until two resets of each delay class have a log or 3 runs have ended.
  The result gives, per reset, the header's reset type and count per CPU, the counters that
  differ from the clean reboot's log, and the last ring buffer lines if there are any, and
  says what differs between a load reset, the watchdog bite and a clean reboot.

## Revising

After each test result, a `Spec:` commit adds the result to the Results section and, if no lead
has passed, names the next step: the next lead, a combination of the leads that lowered the
reset count, or a new lead from the findings with its reason. Lead 5 (Linux at EL2) comes
only after the other leads and their combinations have failed.

## Acceptance

A lead or combination passes when, on the target configuration with only its parameters set:

- `repeat --times 10 --phase bursts --minutes 30 --uptime 120` has no reset;
- the run of LOAD test 2 (all phases at 30 minutes) has no reset;
- every run's summary shows CL4 and CL5 entered on every cluster and SS1 on the system domain;
- in a 2-minute idle after boot settles (the load test's `run --phase idle --minutes 2
  --uptime 300`), the share of the idle time Linux spends in each of CL4, CL5 and SS1, from the
  domain idle state time counters, is at least Windows' share in the idle periods of the lead 6
  trace. Windows' shares, from its coordinated idle entry and exit events (per period, idle
  before and idle after the bursts, and their mean, which is the reference):

  | State | Idle before | Idle after | Mean |
  |---|---:|---:|---:|
  | cluster 0 CL4 | 15.2 % | 18.0 % | 16.6 % |
  | cluster 0 CL5 | 24.8 % | 39.9 % | 32.4 % |
  | cluster 1 CL4 | 17.5 % | 13.3 % | 15.4 % |
  | cluster 1 CL5 | 47.7 % | 53.3 % | 50.5 % |
  | cluster 2 CL4 | 19.6 % | 15.6 % | 17.6 % |
  | cluster 2 CL5 | 33.4 % | 38.6 % | 36.0 % |
  | system SS1 | 28.1 % | 55.5 % | 41.8 % |

  Windows logs no cluster state for the cluster whose CPU enters SS1, so its CL5 shares above
  leave out SS1 time they include on Linux and are low; the "idle before" period began 77 s
  after boot; 3,216 events were lost. The table is a lower reference, not Windows' residency.
  Windows' clusters 0, 1 and 2 are matched to Linux's `power-domain-cpu-cluster0` to `2` in
  CPU order. Time in a deeper state counts toward a shallower state's share: CL4's share is
  the time in CL4 plus CL5, and SS1's is the time in SS1 plus any deeper system state. CL5 has
  to reach Windows' CL5 share on its own. The summary still gives each state's own share. A lead that lowers a state's share below Windows' (as lead 1's vetoes cut the
  entries) fails acceptance even without resets;
- one suspend and wake through the Pi (specs/PI-BENCH.md) during which the system domain's SS3
  usage count rises.

Linux's shares come from the `Time(ms)` column of `/sys/kernel/debug/pm_genpd/<domain>/
idle_states`: the load test reads it with the usage counts and the summary gives each state's
time in the phase divided by the phase's length.

**Owner test, optional and not part of acceptance:** with the charger unplugged, the battery
drain over an hour at idle and over an hour in suspend, under each OS. The Pi cannot unplug the
charger.

The passing change is then made unconditional (no parameter, on by default), the acceptance
runs are repeated on that build, and the pull request for this branch carries it.

## Tests

1. **Unattended.** Unit tests for the load test additions (made-up data, no SSH): the GRUB
   drop-in text, checking `/proc/cmdline` and the parameter read-back, choosing when to start a
   late cdsp from the providers' `state_synced`, and the veto counts in the summary.
2. **Unattended.** The kernel build workflow builds `cluster-fix`. On the laptop the build
   boots with no parameters, lists `cluster-cl4` and `cluster-cl5` on every cluster domain and
   `cluster-ss3` on the system domain, and every lead's parameter reads back as off.
3. **Unattended.** Baseline: the target configuration with no lead, `repeat --times 3 --phase
   bursts --minutes 30 --uptime 120`. The summary gives the resets and the entries per second
   of each state.
4. **Unattended.** Lead 1 with the baseline's `repeat`. The summary gives vetoes per reason
   and the entries per second against the baseline and Windows (100 to 230 a second per
   cluster at idle).
5. **Unattended.** Lead 2, the same.
6. **Unattended.** Lead 3, the same.
7. **Unattended.** Lead 4, the same; the summary says when the cdsp started and why. Then,
   only once leads 2 to 4 and the combinations named in Results have failed, lead 5 (Linux at
   EL2) the same way.
8. **Unattended.** Any lead or combination with no reset in 3 runs: the acceptance runs; tests
   9 and 10 are then not run.
9. **Unattended.** Lead 6: the Windows and Linux traces and their comparison. The summary lists
   the differences around a power-down; each becomes a new lead screened as test 3.
10. **Unattended.** Lead 7: the memory map and SMMU comparisons (read only), then the device
   bisection runs. The summary lists the regions and devices that differ and the resets of each
   bisection variant.
11. **Unattended.** The passing change made unconditional: the acceptance runs again, then one
   suspend and wake through the Pi (specs/PI-BENCH.md) to show that suspend still works.

12. **Unattended.** Lead 27, firmware files: the result in Results gives the two devcfg values,
    the log SCM calls and what the Windows drivers do, each with the file and offset it came
    from in the work directory.
13. **Unattended.** Unit tests for the staged reader (made-up data, a sparse file for
    `/dev/mem`, no SSH): the order of the stages, no stage read before the previous line is
    acknowledged, the classification of an address in System RAM, in a carve-out and in
    neither, the stages left out when told to stop at the classification, and a reset
    attributed to the stage whose line is missing.
14. **Unattended.** Lead 27, staged read on the idle laptop: the summary names the last stage
    that read and, after a reset, the stage and address that reset. If the whole area read, the
    screening `repeat` with `--tzlog` follows.

15. **Unattended.** Lead 28, firmware files: the result gives the range check, the copy's
    conditions and place in start-up, and the buffer address chosen with its reason, or says
    why no address can work.
16. **Unattended.** Unit tests for `--tzlog copy` (made-up data, a sparse file for `/dev/mem`,
    no SSH): the two writes in order and acknowledged, a reset attributed to a write, a buffer
    with the magic, with the pattern and with neither, and the pattern written again after a
    read.
17. **Owner** (at the laptop for the power button: an armed copy that goes wrong may stop
    every start until the laptop is powered off). Lead 28 on the laptop: the pattern through a clean reboot, then the steps
    in order. The summary says for each step whether a copy arrived and shows the decoded log.

Tests stop at the first lead that passes test 8; the leads after it are not run.

## Results

Build `7.4.0-rc5-a14-cluster-fix-32` runs tests 2 to 4. It carries this branch's five patches,
numbered 0016 to 0020 at the time, without the two patches `main` has gained since (the USB-C
PHY and the RTC offset); the rebased branch numbers them 0018 to 0022.

- **Test 2:** the build boots with no parameters. Every cluster domain lists `cluster-cl4` and
  `cluster-cl5`, the system domain `cluster-ss3`, all three are entered, and every lead's
  parameter reads off (`veto` N, `veto_bias_us` 10000, `veto_history` 5, `keep_proxy` and
  `late_boot` empty, `pwr_state` N).
- **Test 3:** 3 of 3 runs reset, 188, 1312 and 1039 s into the bursts (uptime 309, 1432 and
  1161 s), and once more at uptime 28 s while run 3 waited for its uptime. Every reset is a
  PS_HOLD hard reset with no PMIC fault. Entries per second in the bursts, per cluster: CL4 0.8
  to 3.6, CL5 7.8 to 33; SS3 16 to 17 completed on the system domain, with about as many again
  refused (genpd's `usage` already leaves the refused ones out, so about 32 requests a second,
  about half refused). In the 2-minute idle after the bursts:
  CL4 12 to 31, CL5 38 to 76, SS3 79 to 80. With CL4 below CL5 the clusters enter cluster
  states at about 10 to 37 times a second under load, far below LOAD test 10's 6,000 to 20,000
  with CL4 alone, and the resets remain.
- **Test 4, lead 1** (`cpuidle_psci_domain.veto=1`, read back as Y on every boot): 2 of 3 runs
  reset, 1075 and 16 s into the bursts (uptime 1196 and 137 s); run 2 ran 30 minutes without
  one. Every reset is a PS_HOLD hard reset with no PMIC fault. Entries per second in the bursts,
  per cluster: CL4 0.4 to 1.2, CL5 2.7 to 7.5, a quarter to a third of test 3's; SS3 1.4 to 1.6
  completed, with refusals 0 to 9 % of that (test 3: about half of the requests refused). In the idle after
  the bursts: CL4 0.7 to 3.8, CL5 5.2 to 16, SS3 2.6 to 2.9, below Windows' 100 to 230 cluster
  entries a second. Vetoes in 30 minutes of bursts (run 2), per cluster: bias 7,212 to 32,420,
  history 358 to 11,731, ipi 9 to 63; the system domain only 4 (ipi). The vetoes do not stop
  the resets, but they lower their rate: pooled with the combination, the `veto=1` runs had 4
  resets in 5,344 s of bursts, one per 1,336 s, against one per 335 s in the other runs on the
  cluster-fix builds, in step with the cut in entries (see Findings).

Build `7.4.0-rc5-a14-cluster-fix-36`, the rebased branch (patches 0018 to 0022 on `main`), runs
test 5 on. On it test 2 passes again: CL4 and CL5 on every cluster, every lead parameter off.

- **Test 5, lead 2** (`qcom_q6v5_pas.keep_proxy=cdsp`; the kernel logs that the cdsp keeps its
  proxy votes past handover): 3 of 3 runs reset, 292, 544 and 72 s into the bursts (uptime
  413, 665 and 193 s), PS_HOLD hard resets with no PMIC fault. Entries per second in the
  bursts, per cluster: CL4 0.9 to 3.8, CL5 9.1 to 32, SS3 15 to 16, as in test 3; the system
  domain still enters SS3 with the cdsp's CX, MXC and NSP held at the top level, and 55 to 75 %
  of those entries are rejected. Before the run 3 reset soccp, cdsp and adsp each reported a
  watchdog crash within 34 ms, after the last sample. Keeping the cdsp's votes does not stop the
  resets.
- **Test 6, lead 3** (`qcom_q6v5_pas.pwr_state=1`): no run started. Every boot with the
  parameter reset about 20 s in, before the journal reached the disk: the Pi's gadget was
  enumerated again every 26 s for 10 minutes, and the load test gave up after its 600 s wait
  with the drop-in still installed. The laptop was recovered through the Pi keyboard (the GRUB
  console, booting the test kernel without the parameter) and the drop-in removed. With the
  AOSS `pwr_state on` messages sent at each subsystem's start, the laptop does not stay up; no
  boot reached the point where the summary could count them.
- **Test 7, lead 4** (`qcom_q6v5_pas.late_boot=cdsp`): the run started the cdsp at uptime 90 to
  91 s on each of the six boots; two interconnect providers (`16e0000.interconnect`,
  `interconnect-1`) never synced their state, so the 90 s limit decided every time. 3 of 3 runs
  reset, 47, 356 and 1085 s into the bursts (uptime 168, 476 and 1206 s), PS_HOLD hard resets
  with no PMIC fault. Entries per second in the bursts: CL4 0.6 to 4.4 per cluster, CL5 7.7 to
  37, SS3 16 to 17, as in test 3. A cdsp started after boot still lets the resets happen.

No lead passes alone. Lead 1 is the only one that lowered the reset count (2 of 3), and lead 3
does not boot. The combination to run is leads 1, 2 and 4 together (`cpuidle_psci_domain.veto=1
qcom_q6v5_pas.keep_proxy=cdsp qcom_q6v5_pas.late_boot=cdsp`): slower cluster power-downs, the
cdsp's votes held, and the cdsp started late. It runs test 7's `repeat`. If it resets too, every
lead and named combination has failed, and lead 5 (Linux at EL2) is next.
- **Test 7, leads 1, 2 and 4 combined** (all three parameters read back on every boot): 2 of 3
  runs reset, 18 and 635 s into the bursts (uptime 140 and 757 s); run 3 ran 30 minutes
  without one. Entry rates and vetoes match test 4 (CL5 3.0 to 7.8 a second per cluster, SS3
  1.5 to 1.6). Before the run 2 reset, soccp and the cdsp reported a fatal error 5 ms apart.
  The combination does no better than lead 1 alone.

Every lead and the named combination has failed, so lead 5 (Linux at EL2) is next. Checks on
the laptop, all read-only, found three things lead 5 as written cannot get past:

- The laptop's `tcblaunch.exe` is version 10.0.28000.3501. slbounce's author states that newer
  `tcblaunch.exe` versions dropped the error handling slbounce relies on; the newest version
  reported to work is 10.0.26100.1742. An older copy would have to come from somewhere other
  than this laptop's Windows partition.
- GRUB cannot load a UEFI driver, and slbounce's author does not support it; slbounce is loaded
  by systemd-boot (from `/EFI/systemd/drivers/`) or by a UEFI shell script before the boot
  loader. Either changes the boot chain beyond a GRUB entry, and systemd-boot as a boot option
  writes a UEFI variable.
- The A14 kernel config has no `CONFIG_EFI_ARMSTUB_DTB_LOADER`, so a kernel started from a UEFI
  shell cannot take the EL2 device tree with `dtb=`.

Secure Boot is off, as slbounce requires. No report of slbounce on a Snapdragon X2 Elite was
found.

The owner decided: the laptop's own `tcblaunch.exe` first, and GRUB chainloading
systemd-boot to load slbounce (see Lead 5).

- **Lead 5, Linux at EL2** (`7.4.0-rc5-a14-cluster-fix-36` with the EL2 device tree built from
  patch 0023 on the lab computer, through GRUB, systemd-boot and slbounce with the laptop's
  `tcblaunch.exe` 10.0.28000.3501): the first boot reached SSH with `CPU: All CPU(s) started at
  EL2` and `/dev/kvm`; test 2's checks pass at EL2 (CL4 and CL5 on every cluster, SS3, all
  entered, every lead parameter off, soccp, adsp and cdsp up). The screening `repeat`: 3 of 3
  runs reset, 222, 1096 and 357 s into the bursts (uptime 344, 1217 and 478 s), PS_HOLD hard
  resets with no PMIC fault, every boot through the EL2 entry. Entries per second in the
  bursts: CL4 0.9 to 5.0 per cluster, CL5 8.5 to 36, SS3 16 to 17 with 73 to 98 % rejected,
  as in test 3.
- **Every boot starts at EL2.** The kernel log of every boot in the laptop's journal (from
  2026-12-05 18:19 on) reads `CPU: All CPU(s) started at EL2`, including the GRUB boots of
  tests 5 to 7, which had no slbounce, and the `main-24` boot after the slbounce files were
  removed; KVM initialises on each. Linux on the A14 does not run under a hypervisor at EL1, so
  the hypervisor premise of lead 5 does not hold, and lead 5 differed from test 3 only in its
  boot path and the GPU zap shader.

Every lead and named combination has failed, lead 5 included. The kernel build of patch 0023
had not finished when lead 5 ran; the EL2 device tree it ran came from the same source.

- **Lead 6, Windows trace** (6.6 minutes, WPR Power profile with Qualcomm-Combined-Subsystem-
  Driver, Qualcomm-PEP-ETW_Telemetry, Kernel-Pep and PDC): the two Qualcomm manifest providers
  log no runtime messages (none from the subsystem driver, 10 device statistics from the PEP);
  the PEP's AOSS and RPMh traffic goes through WPP, whose control GUIDs are not registered, so
  it is not in the trace. The coordinated idle states are: at idle each cluster enters CL4
  and CL5 together 5,000 to 10,200 times a minute (83 to 170 a second) and the system SS1
  (`0x02000154`) 4,700 to 5,400 times (80 to 90 a second); in the bursts each cluster enters
  them 3,500 to 4,000 times a minute (about 60 a second) and SS1 falls to 33 to 160. These are
  selected minutes; over the whole trace a cluster enters 3,550 to 10,450 a minute, and half or
  more of the intervals are shorter than the wake latency, so they count attempts. DRIPS
  (`0x0200c354`, the state the device tree calls SS3) is entered 0 times in the trace; the
  kernel's events 83 and 84 for it (`StateIndex=8`, `VetoReason=5`) alternate 17,038 times
  each, a set and a clear whose meaning is not decoded, plus 17 each of reasons 134 to 136.
  Linux requests SS3 16 to 17 times a second in the bursts (test 3), so the system state Linux
  uses at runtime is one Windows did not enter in this trace.
- **Lead 7, memory map** (UEFI map from an `efi=debug` boot, `/proc/iomem`, the device tree's
  carve-outs): no region the firmware marks reserved, runtime or MMIO is in Linux's usable RAM
  (the only overlap is ACPI reclaim memory, kept reserved inside System RAM as usual); 19 of the
  21 fixed carve-outs lie in firmware-reserved memory and the other two in holes of the map;
  every firmware-reserved region without a carve-out stays out of System RAM. No difference.
- **Lead 7, SMMU mappings** (the device tree against the IORT Windows gets): 115 stream IDs
  match. Windows maps further streams of enabled devices that Linux does not (GPU 2, 4 and 7,
  MDSS `0x1de1`, crypto `0x83`, camera `0x1800` to `0x19a0`; by their input IDs probably
  content-protection streams), and Linux maps streams Windows leaves to the firmware (the adsp
  and cdsp remoteprocs, the GPI DMA and QUP wrappers). Coherency differs: the IORT marks the
  page-table walks of the apps and Adreno MMU-500s non-coherent and the USB controllers and
  the adsp and cdsp fastrpc compute banks non-coherent (CCA 0), while the device tree marks
  them all `dma-coherent`. PCIe, the SMMUv3 and UFS are coherent on both.

Two new leads follow from these, each a device tree variant built by patch 0024 and installed
as the test kernel's `/boot/dtb-<release>` (the original kept and put back after), screened
with test 3's `repeat`:

8. **SS1 at runtime** (`glymur-asus-zenbook-a14-ux3407na-ss1.dtb`): the system domain has
   SS1 (`0x02000154`, entry and exit latency 100 us, minimum residency 7500 us, from the
   firmware's `_LPI`) as its only state, in place of SS3, as Windows idles. If it passes, the
   acceptance requirement of SS3 entries is read as SS1 entries, the system state Windows
   enters at runtime, and keeping DRIPS for suspend becomes its own step.
9. **Coherency as the IORT** (`glymur-asus-zenbook-a14-ux3407na-noncoherent.dtb`): the two
   MMU-500s, the enabled USB controllers and the fastrpc compute banks without
   `dma-coherent`.

The device bisection of lead 7 follows them. The Linux side of lead 6 (the ftrace of RPMh
messages around SS3) is recorded in the next result.
- **Lead 6, Linux trace** (`7.4.0-rc5-a14-cluster-fix-37`, target device tree with SS3, 6
  minutes from uptime 22 s, on a boot with `efi=debug`, ftrace of `psci_domain_idle_enter` and
  the RPMh messages; a first attempt was lost when the laptop reset 30 s into its bursts): early
  in the boot the last CPU of the system asked PSCI for SS3 (`0x0200c354`) 840 to 890 times a
  second at idle and 480 in the bursts, more often than the
  genpd counters show as entries, since most of those requests are refused (rejected).
  RPMh carried 20,506 messages in the 6 minutes: 10,960 active votes and 4,773 each of sleep
  and wake set rewrites, which Linux makes before a system power-down when the votes have
  changed; 14,653 of them came within 5 ms before an SS3 request. Windows' RPMh traffic is not
  in its trace (WPP), so the comparison rests on the state choice: Windows never requests
  DRIPS at runtime.
- **Lead 8, SS1 at runtime** (the SS1 device tree built from patch 0024, installed as the
  test kernel's device tree; the system domain lists only `cluster-ss1` and enters it): 3 of
  3 runs reset, 16, 48 and 1753 s into the bursts (uptime 138, 169 and 1873 s), PS_HOLD hard
  resets with no PMIC fault. Entries per second in the bursts: CL4 0.9 to 3.6 per cluster,
  CL5 8.6 to 45, SS1 16 to 18, with rejection counts 0.6 to 2.2 times the entry counts (SS3
  in test 3 had a similar share). SS1 in place of SS3 does not stop the resets.

The target configuration now follows Windows (SS1 at runtime, SS3 for suspend; see Target
configuration and Acceptance), so the remaining leads run on lead 8's device tree as their
baseline, and its 3 of 3 resets stand as the baseline result.
- **Idle residency on the SS1 target** (`run --phase idle --minutes 2 --uptime 300`, no
  reset): in the 2-minute idle and the 2 minutes after it, each cluster spent 91.5 to 98.3 % of
  the time in CL5 and 0.8 to 3.1 % in CL4, and the system 82.0 to 90.1 % in SS1, against
  Windows' 32 to 51 % (CL5), 15 to 18 % (CL4) and 42 % (SS1). Linux spends more time in the
  deeper states and less in CL4, because its governor picks CL5 whenever the next timer allows.
  Counted as Acceptance counts them (CL4 with CL5), every share is above Windows'.
- **Lead 9, coherency as the IORT** (`7.4.0-rc5-a14-cluster-fix-39`, the noncoherent device
  tree with SS1; the installed blob has 11 `dma-coherent` properties left of 33, but no run
  recorded which tree it booted): 3 of 3 runs reset, 52, 652 and 68 s
  into the bursts (uptime 174, 774 and 189 s), and once more at uptime 57 s in run 3's idle,
  all PS_HOLD hard resets with no PMIC fault. In the bursts the system spent 42 to 44 % of the
  time in SS1 and each cluster 46 to 48 % in CL5. Coherency as Windows has it does not stop the
  resets.

- **Lead 7 bisection, GPU group** (`nogpu` device tree, GPU and GMU disabled, SS1 target,
  `7.4.0-rc5-a14-cluster-fix-39`): run 1 started on the boot of the previous tree (the
  noncoherent one), because the run did not reboot after the blob was installed; on `nogpu`,
  2 of 2 runs reset, at uptime 314 and 337 s.

- **Lead 7 bisection, the other groups** (same build and target): cameras 3 of 3 runs reset
  (uptime 445, 140 and 138 s); audio 2 of 3 (uptime 142 and 168 s; run 2 ran 30 minutes
  without one; run 3 reset once more at uptime 9 s in its idle); fastrpc: run 1 ran on the
  boot of the audio tree (a fourth audio run, which reset at uptime 546 s), then 2 of 2 on
  `nofastrpc` (uptime 161 and 593 s); Wi-Fi 3 of 3 (uptime 169, 450 and 133 s). Corrected:
  GPU 2 of 2, cameras 3 of 3, audio 3 of 4, fastrpc 2 of 2, Wi-Fi 3 of 3. No group's variant
  ran without a reset, so none is split further: with any one of GPU, cameras, audio, fastrpc
  or Wi-Fi disabled the resets remain. The video codec was already disabled.

Lead 7 found no difference in the memory map, and neither the coherency nor the device groups
stop the resets. The one setting that ever stopped them with a cluster state on is the cdsp
kept from starting (LOAD test 15, CL4 alone, 0 of 3), and TZ's forced stops before resets name
soccp, then the cdsp and adsp. The next lead narrows that down on the target configuration.

10. **Remote processor bisection** (patch 0027 builds `nocdsp`, `noadsp` and `nosoccp`
    device trees on the SS1 target, each with one remoteproc node disabled): test 3's `repeat`
    on each, in that order, stopping at the first with no reset in 3 runs. A disabled
    remoteproc is not a fix (it is a workaround setting); a variant without resets says which
    subsystem the next lead acts on, for example its start-up order, its votes or its memory.
- **Lead 10, remote processor bisection** (`7.4.0-rc5-a14-cluster-fix-39`, device trees built
  from patch 0027, SS1 target): without the cdsp, run 1 started on the boot of the previous
  tree and reset at uptime 265 s with the cdsp running; on `nocdsp` 2 of 2 reset (uptime 314
  and 857 s); without the adsp 3 of 3 (uptime 238, 341 and 306 s); `nosoccp` 3 of 3 (uptime
  164, 164 and 305 s), but that tree only keeps Linux from attaching to soccp, which the boot
  firmware starts and which keeps running. The resets remain without the cdsp or without the
  adsp; soccp was never stopped. LOAD test 15 (no cdsp, CL4 alone, released kernel, 0 of 3)
  differs from `nocdsp` in CL5, the system state and the build at once and was not repeated.

Device groups, subsystems, coherency, the memory map, the system state and the governor have
all been changed without stopping the resets, while turning the cluster states off stops
them. Every run so far had the kernel itself at EL2 (VHE): the firmware starts Linux at EL2.
Windows runs its kernel at EL1 under Hyper-V at EL2, and Qualcomm's own kernels run at EL1
under their hypervisor. Lead 11 compares the two splits. (Every idle state the A14 uses is a
retention state, with the power-down type bit clear in its PSCI value, so the kernel calls the
firmware directly and runs no resume path of its own after a cluster power-down; the exception
level is the only difference lead 11 tests.)

11. **Kernel at EL1** (`kvm-arm.mode=nvhe`): the kernel drops to EL1 at boot and KVM keeps only
    its nVHE hypervisor at EL2, the split Windows has. If it resets too, `kvm-arm.mode=none`
    (kernel at EL2, no KVM) follows, which separates KVM's EL2 setup from the kernel's own.
    Neither is a module parameter: the load test checks them on `/proc/cmdline` only, and the
    summary's kernel log shows the mode (`kvm [1]: Hyp nVHE mode initialized successfully`,
    or no KVM line for `none`). Each runs test 3's `repeat` on the SS1 target.
- **Lead 11, kernel at EL1** (`7.4.0-rc5-a14-cluster-fix-39`, SS1 target; the kernel log
  read `kvm [1]: Hyp nVHE mode initialized successfully`): 3 of 3 runs reset (uptime 313, 138
  and 213 s). With `kvm-arm.mode=none` (`KVM disabled from command line`, kernel at EL2): 3 of
  3 (uptime 187, 236 and 145 s), and once more at uptime 17 s in run 2's uptime wait. Neither
  the exception level of the kernel nor KVM changes the resets.

Leads 6 and 7, and the leads they produced (8, 9, 10, the device bisection) and lead 11, have
all failed. The next step needs the owner.

The owner chose lead 12: Qualcomm's governors in full.

12. **Qualcomm's LPM governor and cluster governor** (`cpuidle.governor=qcom-cpu-lpm`, patch
    0028). Qualcomm's own kernel for SM8850 and Glymur (`drivers/cpuidle/governors/
    qcom-lpm.c`, `qcom-cluster-lpm.c` and `qcom-lpm.h`, release `kernel.lnx.6.12.r70-rel`, the
    copy behind the round 3 research) idles the CPUs with its own cpuidle governor and gates
    each cluster and system power-down with a cluster governor:
    - The CPU governor predicts each CPU's idle period from its last five residencies (a
      repeating pattern by standard deviation, or premature exits per state) and from IPI
      arrival intervals, picks the deepest state the latency limit, the next timer and the
      prediction allow, and arms a timer that wakes the CPU from a shallow state when the
      prediction was short. It tracks pending IPIs through the `ipi_raise` and `ipi_entry`
      tracepoints and idles in WFI while one is pending.
    - The cluster governor attaches to each CPU PM domain (clusters 0 to 2 and the system
      domain) through a `qcom,lpm-cluster-dev` device, as Qualcomm's Glymur device tree has
      them, with a premature count of 2. On `GENPD_NOTIFY_PRE_OFF` it refuses the power-down
      when a CPU of the domain has an IPI pending, when the CPUs' latency limit is below the
      state's wake latency, or when the domain's last five residencies (all younger than 40 ms)
      predict a stay shorter than the state's minimum residency; it then arms a timer so the
      domain is not held off past the next state's residency. It passes the CPUs' predicted
      wake-ups to genpd (`GENPD_FLAG_MIN_RESIDENCY`) as the domain's next wake-up.

    Lead 1 kept upstream's cpuidle governor and added only veto checks in the genpd
    governor: a pending call-function IPI or queued work (upstream's own check plus the
    scheduler's), a 10 ms bias after every power-on, and an average of recent residencies.
    Lead 12 replaces the CPU governor itself (prediction, IPI tracking, the wake-up timer),
    tracks IPIs as they are raised rather than as they are queued, has no bias timer (Glymur
    does not set `qcom,use-cluster-bias-timer`), restricts by premature exits per state, adds
    the latency check, and feeds predicted wake-ups into genpd's state choice.

    The port leaves out what the upstream kernel lacks: the WALT scheduler bias, the Android
    vendor hooks (`select()` covers their IPI bail-out and timer cancel), and the sysfs
    controls. Its rating is 1, so it runs only when chosen on the command line, and the cluster
    notifiers act only while it runs. It runs test 3's `repeat` on the SS1 target; the
    summary's domain lines give the residency shares Acceptance asks for.

Next: lead 12.
- **Lead 12, Qualcomm's governors** (`7.4.0-rc5-a14-cluster-fix-41`, SS1 target,
  `cpuidle.governor=qcom-cpu-lpm`; the kernel log shows the four cluster governor devices and
  `cpuidle: using governor qcom-cpu-lpm`, and the governor read back on every boot): 3 of 3
  runs reset, 756, 567 and 20 s into the bursts (uptime 877, 689 and 140 s), one reset per
  448 s of bursts. The USB drop came 6.6, 6.8 and 22.2 s after the last sample; before the
  first, soccp, the cdsp and the adsp reported watchdog crashes. In the bursts each cluster
  completed CL5 7 to 18 times a second and the system SS1 16 times (17 requested), about as in
  test 3, and the governor refused most of cluster 0's CL4 requests. Qualcomm's governors do not
  stop the resets and do not lower the entry rate much on this load.
- **Reset delay classes** (review enquiry 1, from existing logs; the Pi's USB log covers
  2026-12-04 on): of 61 counted resets with a USB drop, 36 came 6 to 11 s after the last sample
  and 25 at 15 to 25 s. A remoteproc crash was logged before 9 of the 36 and before none of
  the 25. Both classes appear on nearly every variant with more than two resets: tests 3, 5 and
  7, the combination, lead 9, the device bisection, the remote processor bisection (including
  without the cdsp), lead 11 and lead 12; lead 5's three and lead 8's three are all in the 20 s
  class. The class does not follow the variant. The table is in the work directory.

- **Lead 13, a deliberate `qcom_wdt` bite** (`7.4.0-rc5-a14-main-24`, idle; systemd's petting
  turned off, the watchdog opened, set to 30 s, petted once and closed without the magic
  character at 08:50:53): the kernel logged `watchdog0: pretimeout event` 28.3 s later, then 1 s
  after that soccp reported `fatal error received: sys_m_smsm.c:512:TZ force stop` and the cdsp
  and adsp `err fatal notification received from TZ`; the last sample came at the same second,
  the kernel went on logging (battmgr timeouts, remoteproc recovery) for 6 s, and the USB drop
  came 6.8 s after the last sample. The PMIC read PS_HOLD, `HARD_RESET`, no fault, and the
  watchdog boot status read 0 after this bite too. An APSS watchdog bite therefore takes TZ's
  forced-stop path and gives the 6 s class, and the boot status does not record it. In the real
  resets of the 6 s class no `pretimeout event` line came first (none in any run's netconsole
  log), and soccp's stop arrived as `watchdog received: ... TZ force stop` in 7 of 10: TZ took
  the same path from another trigger than the APSS watchdog.

- **Lead 14, lead 1 at `veto_bias_us=100000`** (`7.4.0-rc5-a14-cluster-fix-41`, SS1 target,
  10 runs): 5 of 10 runs reset, 1635, 68, 36, 291 and 267 s into the bursts; 5 resets in
  11,297 s of bursts, one per 2,259 s. In the bursts each cluster completed CL5 1.7 to 3.0 times
  a second and the system SS1 0.4 times (test 3: CL5 7.8 to 33, SS3 16; lead 1 at 10 ms: CL5
  2.7 to 7.5, SS3 1.5). All five resets were in the 6 s class (USB drop 6.1 to 6.9 s after the
  last sample). The reset rate keeps falling with the number of power-downs: about one per 335 s
  without vetoes, one per 1,336 s at 10 ms, one per 2,259 s at 100 ms. The firmware's `apss`
  sleep counter did not move during the bursts (it counts the system's deeper sleep), and
  soccp slept 5.6 times a second.

- **Lead 13, no APSS watchdog** (`7.4.0-rc5-a14-cluster-fix-42`, SS1 target, approved by the
  owner; `modprobe.blacklist=qcom_wdt` alone did not keep the module out, because the lab's own
  `qcom-wdt.service` loads it, so that service was disabled for the run and enabled again after;
  no `/dev/watchdog` on any boot): the laptop reset rather than hung, 3 of 3 runs, 1300, 72 and
  1072 s into the bursts, one per 815 s of bursts. The USB drop came 22.6 s after the last
  sample in run 1 and 7.1 and 7.0 s in runs 2 and 3: both classes without the APSS watchdog,
  so neither comes from it. No forced-stop line reached netconsole before these three resets.
  The run was stopped after its third reset, in run 3's bursts; its summary was written
  afterwards with `load-test.py report`.
- **Lead 15** started on the SS1 target and was stopped 3 minutes in, after one reset, to fit in
  the run above while the owner was at the laptop. It has not run.

- **Lead 26, bite with the download mode cookie set** (`7.4.0-rc5-a14-main-24`, idle, the owner
  at the laptop; the parameter read back `full`, then `mini`, before each bite, and the driver
  logged no error setting it): both bites reset and booted as a bite without the cookie does.
  With `full` the watchdog's pretimeout came 28.3 s after arming and the USB drop 8.0 s after
  it; with `mini`, TZ's forced stop of soccp, the cdsp and the adsp came 1.0 s after the
  pretimeout and the USB drop 7.0 s after the forced stop. SSH answered 44 s after it stopped
  both times. The camera's frames, one every 10 s, show the firmware logo, GRUB and the login
  screen and no dump mode screen. `logdump` and `LogFs` still read all zeros after each. The
  firmware does not act on the cookie for this reset, or the write does not reach it (the
  cookie was not read back from the register), so the step with a real reset is not run.
- **A reset at idle early in a boot.** The boot after the `full` bite reset by itself about
  59 s in, idle, with no load test and no parameter set; its journal did not reach the disk.

- **Lead 27, firmware files** (test 12; the BIOS 316 capsule's images, offsets in the work
  directory's report): the log is not encrypted. devcfg (`/tz/oem`) has
  `OEM_log_encr_enable` 0 and `OEM_tz_num_of_diag_log_chunks_to_encr` 1, the same in the 310
  and 315 capsules, and QTEE's built-in defaults are the same. The QTEE image holds the diag
  area's address as a constant, `0x146a3000`, size `0x4000`, inside the IMEM the device tree
  maps as `sram@14680000`, and writes it to `0x14680720` at start-up. QTEE has the log calls
  Qualcomm's `tz_log` driver uses: the encrypted-log query (`0x3200010b`) answers 0 here, the
  encrypted-log request (`0x3200010c`) fails unless the query answered 1, and the buffer
  registration (`0x32000106`) is for trusted-application text. No call returns the plain diag
  area; the driver reads it from memory. Every ring buffer line is written only behind a check
  of run-time state (by its inputs probably the debug policy and fuses), so the ring may hold no
  text on a retail laptop; the header's counters are not behind it. Before QTEE clears the
  area at start-up it copies the old content to a buffer whose address the OS left at IMEM
  `0x146807b0`, if `0x146807b8` holds `HLOS` and the address passes a range check. Of the 16
  Windows binaries copied (kernel, loader, the PEP and ten other Qualcomm files) none refers to
  the TZ log; Windows' SCM driver is not among them.
- **Lead 27, staged reader** (test 13): 140 unit tests pass.
- **Lead 27, staged read** (test 14; `7.4.0-rc5-a14-main-24`, idle): with `--tzlog classify`
  the pointer word read without a reset and holds `0x146a3000`, as the image has it; the
  address is in neither System RAM nor a carve-out (it is in the `sram@14680000` device
  region). With every stage, the pointer and the classification arrived and were
  acknowledged, and the laptop reset on the read of the first word of the area, at
  `0x146a3000`; SSH answered 26 s later, and the PMIC read PS_HOLD, `HARD_RESET`, no fault.
  One 32-bit read of the diag area from Linux resets the laptop; the pointer word beside it in
  IMEM does not. The Pi saw the USB drop within 2 s of the read's start (the PMIC reading
  before it at 17:14:14, the drop at 17:14:16), against 6 to 7 s and 20 to 22 s after the last
  sample in the load resets: a forbidden read resets faster than either class. The area did not read, so the screening `repeat` with `--tzlog` is not run.

The firmware files put the protected IMEM range at `0x14693000` to `0x146a3000`, directly below
the diag area, and took the area itself for readable; the read says the area is protected too.
Linux cannot read the TZ log in place.

- **Lead 28, firmware files** (test 15; QTEE and the other images of the BIOS 316 capsule,
  addresses in the work directory's report): no buffer address can receive the copy, so the
  lead stops here.
  - The copy runs once per cold start of QTEE, in its diag set-up, with no debug or
    reset-reason condition. It reads a 64-bit address at `0x146807b0`, wants `HLOS` at
    `0x146807b8`, and asks QTEE's access control whether the `0x4000` bytes are RAM below 4 GiB
    that the non-secure OS owns with read and write.
  - That lookup needs QTEE's list of RAM regions, which the image fills in a later start-up
    step than the diag set-up (one writer, called after it). With the list empty the check
    fails for every address and the caller ignores the failure. The same later step creates
    QTEE's mapping of RAM, so a copy that did pass the check would write to unmapped memory.
  - QTEE never clears the two words: a pair that did get past the check would be acted on at
    every start until IMEM lost power.
  - QTEE has a call that sets the two words after the same check (`0x0200030e`, in Qualcomm's
    public header `TZ_DUMP_SET_ADDRESS_TO_DUMP_TZ_DIAG_FOR_HLOS`). No other image of the
    capsule (XBL, the RAM dump image, SDI, UEFI) uses the words or the call.
  - Why the area resets on a read: at start-up QTEE assigns `0x146a3000` to `0x146a7000` to
    itself, and adds read access for the non-secure OS only when a state check is true, the
    same check that comes first in the gate on ring buffer text. On this laptop it is false.
    The firmware's own device tree gives TZ the IMEM from `0x14693000` to `0x146a6fff`.
  - QTEE keeps the area instead of clearing it at start-up when the full-dump bit of the
    download mode register is set (`0x1fd9000` bit 4, the register and bit `qcom_scm` writes
    for `download_mode=full`), so lead 26's cookie did reach the firmware. UEFI's device tree
    describes the area (`TzDiagOffset 0x720`, `TzDiagSize 0x4000`) and the UEFI volume has the
    pointer word's address and the name `TZDIAG_DESCRIPTOR`: UEFI reads the log in place.
- **Lead 28, `--tzlog copy`** (test 16): built; 149 unit tests pass.

The owner chose to run test 17 all the same, at the laptop: it tests on hardware what test 15
read from the image, as lead 27's read corrected an earlier reading. The buffer is `0x4000`
bytes at `0x84800000`, in a range of conventional memory (`0x84400000` to `0x848fffff`) between
two firmware-reserved ranges, too small for a kernel or initramfs and below every boot and
loader allocation of the lead 7 boot (`0xa6c00000` and above). Before the copy is armed, the
address word alone is written by hand, read back, and read again after a clean reboot: without
`HLOS` beside it QTEE ignores it, and the reading says whether Linux may write the word and
whether IMEM keeps it through a reboot. When the tests end both words are written back to zero
and read back.

- **Lead 28 on the laptop** (test 17; `7.4.0-rc5-a14-main-24`, the owner at the laptop): no
  copy arrived, and neither IMEM nor the buffer keeps its content through a reboot.
  - Before arming: the two words read 0. The address word alone (`0x84800000` at
    `0x146807b0`) was written and read back, with no reset; after a clean reboot it read 0.
  - Armed: on the device tree variant with the buffer reserved (`/proc/iomem` showed
    `0x84800000` to `0x84803fff` reserved), the load test filled the buffer with the pattern
    and wrote the address and `HLOS`; every write read back, with no reset. Its run did not
    reboot with the copy armed: the `--dtb` reboot left the uptime under the `--uptime` limit,
    so no second reboot came. The armed reboot was then made by hand (the variant put back as
    the kernel's tree, `systemctl reboot`), with the words and all 4,096 pattern words read
    just before it.
  - After the armed reboot (SSH back in 68 s, no failed start): both words read 0, and the
    buffer read all zeros, neither the pattern nor the `tzdbg_t` magic.
  - No copy came from the clean reboot, so the bite and the load resets with the copy armed
    are not run. The original device tree is back and the words read 0.

Linux has no access to the TZ log on this firmware: not in place, not through a call, and not
through the start-up copy, whose two words are gone before QTEE starts again. The PMIC records
every reset and reboot of this laptop as `HARD_RESET`, and a reboot clears both IMEM and RAM,
so nothing Linux leaves behind reaches the next boot: not these words, not the download mode
cookie of lead 26, not a log in RAM. Two candidate leads follow, neither specified yet:

- **A warm reset.** The PMIC's PS_HOLD reset type is a register setting (hard or warm).
  Qualcomm's own kernels set it to warm when download mode is on, so memory, IMEM and the
  cookie survive. With a warm reset the cookie, the start-up copy and a kernel log kept in RAM
  could each work.
- **UEFI as the reader.** UEFI's device tree describes the diag area and the UEFI volume has
  the pointer word's address and `TZDIAG_DESCRIPTOR`; what UEFI does with the log is not
  decoded.

Still to run, in order: lead 15 (SS1, SS3 and no system state, 5 runs each, on
`7.4.0-rc5-a14-cluster-fix-42`), then leads 16, 17, 18 (the counters are in the load test), 20
to 25.
