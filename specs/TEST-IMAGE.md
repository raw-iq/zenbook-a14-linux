# Test image for the Zenbook A14

Kernels for the Zenbook A14 (UX3407NA) change often, and a new one can break sound, cameras,
Wi-Fi or suspend, or freeze the laptop hours after it booted. This spec defines a small Linux
system that the Pi bench serves to the laptop over USB, and a program on the Pi that runs a list
of hardware checks and long freeze watches in it with nobody present. Every run starts from the
same image and kernel, so a fault seen in it does not come from what is installed on the laptop. The Pi
keeps the results, the kernel log and the point the run had reached. After a freeze and a power
cycle the run goes on by itself.

## Parts

| Part | Where | Purpose |
|---|---|---|
| `test-image/build.py` | run by the `test-image` workflow | builds the drive image |
| `test-image/files/` | copied into the image | boot service, heartbeat, light load, configuration |
| `test-image/image-test.py` | runs on the Pi as root | prepares the drive, starts a run, runs the checks, keeps the state |
| `test-image/test_*.py` | the workflow | unit tests |
| `test-image/boot-test.py` | the workflow | boots the built image in QEMU and runs the program against it |

All programs are Python 3, standard library only. External tools are called with `subprocess`.
Nothing in the Pi bench image changes.

## Image

- **One file,** `a14-test-image.img`: a GPT with one FAT32 EFI system partition. The laptop's
  firmware and QEMU boot the same bytes.

| Path | Content |
|---|---|
| `EFI/BOOT/BOOTAA64.EFI` | GRUB for arm64 with its modules built in (`grub-mkstandalone`) |
| `grub.cfg` | one entry, no menu delay |
| `vmlinuz`, `a14.dtb` | from the pinned kernel release |
| `root.cpio.zst` | the root file system, modules included, unpacked into memory by the kernel |
| `run.cpio` | written by the Pi: SSH key and run settings; an empty archive in the built image |
| `firmware.cpio` | written by the Pi when it has the ASUS firmware; an empty archive in the built image |

- **Pinned inputs** in `test-image/inputs.json`: the kernel release (tag, file names, SHA-256),
  the Ubuntu 26.10 archive snapshot (timestamp) and the linux-firmware tag and SHA-256. The first
  kernel is `7.4.0-rc6-a14-main-56`. `build.py --kernel-deb FILE --dtb FILE` takes another kernel.
- **Reproducible:** two builds from the same commit give the same SHA-256. Timestamps come from
  `SOURCE_DATE_EPOCH` (the commit time), file order is sorted, and machine-id, host keys, the
  FAT volume id and the GPT ids are fixed or made at boot.
- **Root file system:** `mmdebstrap` with systemd, `openssh-server`, Python 3, `iw`,
  `wpasupplicant`, `efibootmgr`, `alsa-utils`, the A14 sound topology and UCM files (built as
  `setup/a14-setup.py` does), Mesa, `vkmark`, `v4l-utils`, `stress-ng`, `ethtool`. No desktop.
  linux-firmware files are limited to the directories the A14 uses.
- **Device tree:** GRUB loads `a14.dtb` only when the DMI product name contains `UX3407NA`. In
  QEMU the machine's own device tree is used.
- **Command line:** `clk_ignore_unused pd_ignore_unused regulator_ignore_unused
  softlockup_panic=1 hung_task_panic=1 panic=10 module_blacklist=nvme console=tty0`, plus
  `console=ttyAMA0` in QEMU. The internal disk is therefore not visible, and no file system of
  the laptop is mounted.
- **No secrets and no ASUS files** are in the built image. SSH accepts keys only.
- **Size:** the build warns when the image passes 700 MB and fails past 1 GB.

## Boot behaviour

1. **Return to the image.** The service `a14-test-rearm` runs as early as the EFI variables are
   writable. It sets `BootNext` to the entry the image was started from (`BootCurrent`), if that
   entry has the label the Pi gives its own entry (`A14 test image`). A reset
   or a power cycle in the middle of a run therefore boots the image again. When the run ends the
   Pi has the entry deleted and `BootNext` cleared, and the laptop boots its own install. A kernel
   that stops before this service returns to the own install at the next power cycle. In QEMU the
   service finds no entry with that label at first and says so; the QEMU test then makes one.
   The variables can appear after the service has started, so it waits up to 60 s for them and
   mounts efivarfs when nothing else could. On a machine with EFI firmware the service fails when
   `BootCurrent` never appears.
2. **Network.** The USB link gets its address from the Pi. SSH host keys come from
   `run.cpio`, made by the Pi for the run, so the Pi knows the image from the laptop's own
   install by its host key.
3. **Kernel log.** netconsole sends every kernel message to the Pi over the USB link.
4. **Safeguards.** `kernel.panic_on_rcu_stall=1`. systemd does not use the hardware watchdog;
   the heartbeat does.
5. **Power key.** A short press of the power button does nothing, because logind ignores the key.
   Holding the button still cuts the power in hardware.
6. **Screen.** The first console shows a login prompt below a short text. The screen can stay the
   same for hours in a healthy run, so the text gives the test for a running laptop: press a letter
   key, and if the letter shows on the screen the laptop runs. If nothing shows, wait two minutes
   for the image to reset the laptop by itself. If it is still stuck, hold the power button until
   it is off and press it again. The text has a few lines of at most 90 characters.

## Heartbeat

`a14-heartbeat` finds a stuck CPU, names it, and lets the hardware reset the laptop. systemd's
own use of the watchdog cannot do this: PID 1 needs only one working CPU.

- One process is pinned to each CPU and notes the time every 2 s in shared memory. They are
  processes because the threads of one Python program share a lock, and a thread stuck with it
  would stop the main one before it could name the CPU. The main process sends one line a
  second to the Pi over UDP: the sequence number, the uptime, the age of each CPU's last note, the
  battery and charger state, and the hottest temperature. Another process reads the battery and
  the temperatures, so a driver that does not answer cannot delay a pet.
- A CPU's note is one aligned 8-byte value. It is stored and read in one piece, so the main process
  sees either the old time or the new one and never a part of a note.
- The main process pets `/dev/watchdog0` (30 s timeout) only while every CPU's note is younger
  than 10 s. When one is older it logs the CPUs, says so to the Pi and stops petting for good.
- The main process runs as `SCHED_FIFO`, unpinned. The Pi sends it a datagram every second, which
  wakes it as well as its own timer does, so a timer lost with a stuck CPU does not stop it.
- With no watchdog device (QEMU) it does everything else.

A freeze ends in one of three ways, and the Pi records which: `watchdog` (reset within 60 s of the
last pet), `panic` (the RCU stall panic came first) or `power cycle` (neither did).

## Run

`image-test.py`, on the Pi:

| Command | Action |
|---|---|
| `prepare --image FILE [--firmware DIR]` | Copy the image to `/srv/bench/image-test/`, write `run.cpio` and, with `--firmware`, `firmware.cpio` into the copy, and keep both checksums. |
| `start [--only NAMES] [--boots N] [--light MIN] [--idle MIN]` | Load the drive, write the state and start the systemd unit. The unit creates a one-time boot entry on the laptop's own install over SSH, reboots it, and runs every step. |
| `resume` | Go on with the run in progress. A systemd unit made by `start` runs it, also when the Pi restarts. |
| `status` | The run's steps with their results, and the step in progress. |
| `report [RUN]` | Print the summary. |
| `stop` | End the run: eject the drive, remove the boot entry and send the laptop back to its own install. It waits 10 minutes for that; the unit goes on with it after that. |

- **Who is responsible:** at every moment either the unit on the Pi is responsible for the run, or
  the laptop's next start goes to its own install. The unit therefore exists before the laptop is
  rebooted, and `start` and `stop` only leave it work to do. A lost SSH session or a restarted Pi
  changes nothing.
- **End of a run**, for whatever reason: the steps left are recorded as `not run`, then the drive is
  ejected, then the boot entry is removed over SSH from whichever system answers, the image or the
  own install. The image runs from memory, so the drive can go at any time, and without it the
  firmware passes over the entry and starts the own install. The run is in progress, and its unit
  stays, until the entry is removed, however long the laptop does not answer. `stop` can be given
  again in that time.
- **The boot entry** is written to the state between its creation and `BootNext`. The program also
  finds it by its label, so an entry is not lost when the program stops between the two.

- **State** is on the Pi in `/srv/bench/image-test/<UTC time>/state.json`, written to a new file
  and renamed. A step is marked `started`, with the boot ID, before it begins and gets its result
  when it ends.
- **The unit across a restart of the Pi:** the Pi's root is a RAM overlay, so `start` writes the
  unit into the read-only root of the running slot as well (`/media/root-ro`, made writable for
  that moment). The end of the run removes it.
- **After a freeze or reset** the program waits for the image to answer with a new boot ID, with
  no time limit, because a power cycle needs a person. The step that was running is recorded as
  `froze` or `reset`, with the end of the heartbeat and of the kernel log, and is not repeated. The
  next step follows.
- **After a restart of the program** the end of a boot it did not see is read from the last lines of
  `heartbeat.csv` and `kernel.log`. A CPU that was named as stuck, or a panic, makes it `froze`;
  without either it is `reset` with the cause not known.
- **Too many failures:** after 5 freezes or resets in one run, the remaining steps are recorded as
  `not run` and the run ends.
- **Starts that never get ready:** a start that ends with no answer over SSH is counted from its
  heartbeats, or from the USB link going down when none came. After 5 in a row the run ends. It also
  ends when a start answers and is not ready after 10 minutes.
- **A reboot the program asks for** (`clock`, `boots`) is one start. The step fails when heartbeats
  of another start came in between, or when the new kernel has run for much less time than has
  passed since the request (more than 100 s are missing).
- **The own install** answers instead of the image (its host key is not the run's): the program
  records it, makes the boot entry again and reboots into the image, at most 3 times in a run.
- `start` refuses without the drive file, with a run in progress, or when the laptop does not
  answer.

### Steps

Each step gives `pass`, `fail`, `skip` (with the reason: a missing file, driver or device), `froze`,
`reset` or `not run`. The numbers it measured are kept with it.

| Step | Passes when |
|---|---|
| `boot` | The kernel release is the pinned one, no systemd unit has failed, and all CPUs are online. |
| `log` | The kernel log has no line of level error or worse outside `test-image/known-log.txt`. |
| `wifi` | A scan finds networks. With Wi-Fi settings on the Pi, the laptop joins the same network and moves 10 s of traffic to the Pi above 20 Mbit/s. |
| `audio` | The sound card and its playback and capture devices exist. A 1 kHz tone on each speaker is recorded by the built-in microphones at least 20 dB above the level with no tone. |
| `cameras` | One frame from the RGB camera and one from the IR camera have the expected size and a pixel variance above a floor. A frame that is dark in both is a `skip` naming the lid and the room. |
| `gpu` | `vkmark` renders off-screen for 30 s on a device that is not a software renderer, and the kernel log has no GPU fault. |
| `clock` | The hardware clock can be read and set, and after a reboot within 180 s and with no network time the system time is within 5 s of the Pi's. |
| `suspend` | 6 suspends with `pm_test=platform` return, then one full suspend is woken by a Wi-Fi magic packet from the Pi, and the kernel's success count rises by 7. |
| `usb-wake` | One full suspend is woken by `bench wake`: the command ends well, says that it woke the host, and the laptop answers within 60 s. Otherwise the Pi sends magic packets and the step fails. A Pi without `bench wake`, or a `suspend` step that froze, gives a `skip`. |
| `boots` | N reboots (default 10) each answer within 180 s with a new boot ID and no failed unit. |
| `light` | The light load runs for its time (default 60 minutes) with every CPU reporting. |
| `idle` | The laptop does nothing for its time (default 60 minutes) with every CPU reporting, and every cluster entered its idle states. |

- **Order:** as in the table. The steps that can freeze the laptop come last.
- **Suspend and the heartbeat:** the watchdog is closed before a suspend and opened after it. The
  clock of the laptop cannot wake it, so a full suspend has one way out: the kernel enables Wi-Fi
  wake (disconnect and magic packet) by default, and the Pi repeats the magic packet every 10 s
  until the laptop answers or 5 minutes have passed. If it still does not answer, the step is
  recorded as `froze` and the run waits for a power cycle like after any other freeze.
- **No way back, no full suspend:** `suspend` and `usb-wake` need the laptop to be associated to
  Wi-Fi, `iw phy ... wowlan show` to list the magic packet, and a ping from the Pi's Wi-Fi
  interface to the laptop's Wi-Fi address to be answered right before the suspend. Without one of
  them, `suspend` does only the `pm_test=platform` suspends, and the full suspend is a `skip` with the reason.
- **Light load** (`a14-light`) imitates a desktop in light use: on random CPUs, bursts of 5 to
  50 ms of work with random pauses, about 5 % of the total, with a short GPU render every 10 s when
  the GPU step passed. Its random seed is in the result, so a run can be repeated.
- **Speaker level** in `audio` never passes the driver's ceiling.
- **Power:** the heartbeat records whether the charger is connected. The run does not need the
  charger, and the summary gives the state for every freeze.

### Results

`/srv/bench/image-test/<UTC time>/` holds `state.json`, `summary.txt`, `heartbeat.csv`,
`kernel.log` (netconsole, with the Pi's receive time) and `versions.json`: the image's SHA-256, the
commit, the kernel release, the BIOS version and the Pi image. `summary.txt` has one line per step.

## Workflow

`.github/workflows/test-image.yml`, on `ubuntu-24.04-arm`, on a push to any branch that changes
`test-image/` or the workflow, and by manual start:

1. The unit tests.
2. Two builds in two separate jobs; a third job fails when their SHA-256 differ.
3. `boot-test.py` on the built image.
4. The compressed image and its SHA-256 as an artifact, kept 30 days.

## Documentation

`docs/test-image.md`. Opening paragraph: a new kernel for the A14 can break hardware or freeze the
laptop hours after it booted; this guide shows how to run a fixed set of checks and freeze watches
from the Pi bench overnight, without touching the laptop's disk, and how to read what they found.
It is for an A14 owner with the Pi bench. Then: getting the image, the firmware files, starting a
run, what the laptop does meanwhile (the screen can stay the same for hours, and a short press of
the power button does nothing), the key test for a running laptop and what to do when it froze (wait
two minutes, then hold the power button and press it again; the run goes on), results, and going
back to the own install.

## Tests

All tests before 5 run in the workflow or on any Linux host.

1. **Unit tests** (unattended): the state file across a stop at every point of a step; the result
   for a new boot ID during a step, for the own install answering, for too many failures and for
   starts that never get ready; the end of a run with a laptop that does not answer; the
   heartbeat's decision to pet for fresh, old and missing notes; notes read on one CPU while
   another CPU writes them; its line format; the archive
   written for `run.cpio`; the known-log filter; the tone level calculation; the magic packet; the
   refusals of `start`; removal of only the boot entry the program made.
2. **Reproducible build** (unattended): the two builds have the same SHA-256.
3. **QEMU boot** (unattended): the built image boots in QEMU's `virt` machine with UEFI firmware
   from a USB drive. SSH answers with the run's host key, no systemd unit has failed, the internal
   disk driver is not loaded, and netconsole lines and heartbeats arrive.
4. **Resume in QEMU** (unattended): `image-test.py` runs `boot`, `log`, a 1 minute `light` and a
   1 minute `idle` against the machine. The machine is killed during `light` and started again: the
   run records `light` as interrupted, goes on with `idle`, and ends with a summary. A second run
   has a CPU note held back by a test switch in `run.cpio`, in the run's first boot only: the
   heartbeat names that CPU and stops petting. A third part makes a boot entry in the machine the
   way `start` does: the image started from it sets `BootNext`, comes back after a power cut, and
   `stop`, given while the machine is off, removes the entry once it is on again. A fourth part
   refuses the program SSH and cuts the power 5 times: the run ends with its steps `not run`, and
   the entry is gone once SSH answers.
5. **On the laptop, short** (unattended, started over SSH): a run with `--boots 2 --light 5
   --idle 5` ends with every step passed or skipped with a reason, the laptop is back on its own
   install, its boot entries are as before, and the disk's partition table is unchanged.
6. **A stuck CPU** (unattended): the test switch of test 4 on the laptop: the watchdog resets it,
   it boots the image again, and the run goes on.
7. **Overnight** (unattended): a run with the default times.
8. **On battery** (owner; no tool on the bench can unplug the charger): test 7 with the charger
   unplugged.

## Limitations

- A freeze that neither the watchdog nor the panic ends needs a person at the power button.
- With the internal disk hidden, no step tests the disk.
- Without ASUS's firmware files, `audio` and the battery readings are skipped.
- The headset jack, HDMI, USB-C display and the lid need hands and are not covered.
