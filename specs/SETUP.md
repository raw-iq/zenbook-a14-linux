# Zenbook A14 setup

## Goal

1. One command, run once after a normal install of Ubuntu Concept 26.10 Snapdragon Edition on the
   ASUS Zenbook A14 (UX3407NA), turns it into a working A14 system: the A14 kernel from this
   repository, its device tree and boot entry, the firmware, sound, the CPU cap and the battery
   charge limit. Without it the Concept image boots, but the display, USB-C, cameras, headset,
   sound, Wi-Fi board data and Bluetooth board data are missing or wrong, and the laptop can reset
   under full load.
2. It changes only what it installs, keeps the Concept kernel as a fallback boot entry, and never
   touches Windows, the disk layout or disk encryption.
3. It works with no network on the laptop: every download can be replaced by a file given on the
   command line, and the Pi test bench can provide the network over USB.

## Starting point

- The laptop has Ubuntu Concept 26.10 Snapdragon Edition installed from
  `stonking-desktop-arm64+x1e-20261113.iso` (or a later Concept 26.10 build), from
  [people.canonical.com/~platform/images/ubuntu-concept/](https://people.canonical.com/~platform/images/ubuntu-concept/),
  next to Windows or alone, and boots it with the Concept 7.3 kernel.
- Only the USB-A port works on the Concept kernel; USB-C data needs the A14 kernel.

## Interface

`setup/a14-setup.py`, one Python 3 file, standard library only. Outside programs (`dpkg`, `dracut`,
`update-grub`, `alsatplg`, `7z`) are called with `subprocess`. The firmware is installed by
`firmware/a14-firmware.py` from this repository, called as a separate program; `a14-setup.py`
does not copy its code.

| Command | Action |
|---|---|
| `a14-setup.py install` | Do everything in Steps; needs root. Running it again on a set-up laptop changes nothing that is already in place and says so per step. |
| `a14-setup.py install --dry-run` | Check, download and build, then print what would be installed where; write nothing outside its cache. |
| `a14-setup.py status` | Per step: in place or not, and the installed kernel releases. |
| `a14-setup.py uninstall` | Remove what this script installed (from its manifest), uninstall the firmware with `a14-firmware.py uninstall`, make the Concept kernel the default entry again and rebuild GRUB. Kernel packages installed by this script are removed too, except the running kernel. |

Options for a laptop without network: `--kernel FILE` (a `linux-image` package built by this
repository's kernel workflow), `--firmware-package FILE` (passed to `a14-firmware.py` as
`--package`), `--topology-source FILE` (the audioreach-topology source archive). `--wifi-country
CC` sets the Wi-Fi regulatory domain (default: asked, two letters). `--cache DIR` as in the
firmware script.

## Steps

1. **Checks:** DMI product `UX3407NA`, `arm64`, Ubuntu 26.10, running as root, BIOS at least the
   firmware package's minimum. Refuses anything else with one line of reason.
2. **Kernel:** download the `linux-image` package of the newest release of this repository's
   kernel workflow (see Kernel releases), or take `--kernel`; check its SHA-256 against the
   release's; install it with `dpkg -i`. Copy the release's A14 device tree to
   `/boot/dtb-<release>`.
3. **Boot entry:** install `/etc/grub.d/42_a14-kernel` (from `setup/grub/`), which lists every
   installed A14 kernel (release names ending in `-a14` or containing `-a14-`) with its `devicetree`
   line and the kernel parameters the A14 needs (`clk_ignore_unused pd_ignore_unused
   regulator_ignore_unused arm64.nopauth`), newest first, before the Concept kernel. Set
   `GRUB_DEFAULT` to the newest A14 entry and show the menu for 3 s
   (`/etc/default/grub.d/90-a14.cfg`), so the Concept kernel stays one key press away.
4. **Firmware:** `a14-firmware.py install` (with `--package` if given).
5. **Sound:** build the A14 topology `GLYMUR-ASUS-Zenbook-A14-UX3407NA-tplg.bin` from
   [linux-msm/audioreach-topology](https://github.com/linux-msm/audioreach-topology) at a commit
   pinned in the script (source archive downloaded and checked by SHA-256, or
   `--topology-source`), with `m4` and `alsatplg`, into `/lib/firmware/updates/qcom/glymur/`.
   Install the A14 UCM files (from `setup/ucm/`) beside `alsa-ucm-conf`'s files without changing
   any package file. The speaker gain ceiling is in the kernel, not here.
6. **CPU cap:** the cap to 2.2 GHz with the schedutil governor, applied by a systemd unit and,
   earlier, by a dracut hook that runs before udev (files from `setup/cpu-cap/`). The laptop reset
   twice under full load at higher clocks.
7. **Battery and Wi-Fi:** a udev rule that stops charging at 80 % and resumes at 75 %
   (`charge_control_end_threshold`, `charge_control_start_threshold` on `qcom-battmgr-bat`); the
   Wi-Fi regulatory domain (`options cfg80211 ieee80211_regdom=<CC>`).
8. **Initramfs and GRUB:** rebuild the initramfs of the new kernel with dracut (it must hold the
   DSP firmware and the CPU cap hook; checked with `lsinitrd`), then `update-grub`, then check that
   the first entry is the new A14 kernel and the Concept entry is still there.
9. **Manifest:** `/var/lib/a14-setup/manifest.json` lists every file installed, every package
   installed and every setting changed, with what was there before; `status` and `uninstall` use
   only it.

The script prints one line per step and ends with: reboot.

## Network during setup

On the Concept image the laptop has no Wi-Fi: linux-firmware's
`ath12k/QCC2072/hw1.0/board-2.bin` has no board data for the A14 (`variant=UX3407Q`), so ath12k
refuses to start until the firmware step has added it. The Concept installer may need a network
too: installing next to Windows can fail in its storage probe
([LP #2168963](https://bugs.launchpad.net/bugs/2168963)) until the clock has synced over a network.
So the install and the first setup run need a wired network on the USB-A port, or the files given
on the command line. Any of these works:

- The Pi test bench's USB network with sharing on (`bench net share on`, to be added to
  [PI-BENCH.md](PI-BENCH.md) once its pull request is merged): the laptop reaches the internet
  through the Pi over the USB-A cable.
- A USB Ethernet adapter on the USB-A port (an AX88179 adapter on a USB 2.0 hub worked in the
  Concept live session), or phone USB tethering.
- No network: the three files downloaded on another computer and given with `--kernel`,
  `--firmware-package` and `--topology-source`.

## Kernel releases

The setup script downloads the kernel without a GitHub token, so the kernel workflow publishes
builds of `main` as GitHub Releases (see the change to [KERNEL-BUILD.md](KERNEL-BUILD.md)): tag and
title are the release name, assets are the `linux-image` package, the A14 device tree and a
`SHA256SUMS` file. Builds of other branches stay workflow artifacts.

## Test install

The test install puts a fresh Concept install on the lab A14 the way a reader of `docs/setup.md`
would: the unchanged Concept image is booted and its installer is driven screen by screen, with
nobody at the laptop. It replaces the laptop's Linux and keeps Windows. The tools:

- **Pi bench:** its drive serves the Concept image, its keyboard does the typing, and its network
  sharing gives the laptop a network (see Network during setup).
- **Camera:** a webcam on the lab computer aimed at the laptop's screen. A frame is taken after
  every key sequence, and the next sequence is sent only once the frame shows the expected
  screen.
- **SSH:** into the live session once it is up, and into the new install after its first boot,
  for every check and command that does not need the screen.

`setup/test-install.py` (one Python 3 file, standard library only, run on the lab computer) does
the mechanical parts: downloads the Concept image named in Starting point into its cache and
checks it against the SHA-256 pinned in the script (the image directory publishes no checksums,
so the pin is taken from the first download and changes only with the image name); copies it to
the Pi (`/srv/bench/drives/`) and loads it as the bench drive; adds a one-time boot entry on the
laptop for the drive's `\EFI\BOOT\BOOTAA64.EFI` (`efibootmgr --create-only`, then `BootNext`;
Secure Boot is off on the lab A14) and reboots it; takes camera frames; sends key sequences
through `bench`; and runs the final checks. The screens in between are read from the frames by
the agent running the test.

The order:

1. Copy the laptop's `~/notes/log.md` to the lab computer (the wipe deletes it), record the
   partition table, turn on the Pi's network sharing, and boot the laptop from the bench drive.
2. In the live session, open a terminal with the keyboard and type the commands that start an
   SSH server with the lab computer's key (the live session has none). Over SSH, check that the
   partition table is the recorded one.
3. Delete the old Linux partitions over SSH: `/boot` (ext4) and the LUKS volume with the LVM root,
   and nothing else. The EFI system partition, Windows and the vendor partitions stay as they are.
   The installer then finds free space next to Windows, as on a laptop installed for the first
   time.
4. Run the installer through its screens with the keyboard, making the choices `docs/setup.md`
   gives: install next to Windows in the free space, with LVM and encryption. A screen that the
   guide does not describe, or describes wrongly, is fixed in the guide. Passwords and the
   encryption passphrase come from files on the lab computer and are typed, never written to the
   repository.
5. After the reboot, type the encryption passphrase at the unlock prompt, log in, and with the
   keyboard install the SSH server and the lab computer's key. Over SSH, put back the lab
   settings (see Not in setup).
6. Eject the bench drive, remove the one-time boot entry if it is still there, and check: the
   Concept kernel is running, Windows is still in the firmware's boot list and its partitions are
   unchanged.

## Not in setup

The lab settings of the test laptop stay out: watchdog and panic parameters, passwordless sudo,
the disk-unlock key file, masked suspend, the saved GRUB default for test kernels.

## Documentation

`docs/setup.md`, titled "Setting up Linux on the Zenbook A14", addresses the reader directly:

1. Opening paragraph: what the reader ends up with (Ubuntu on the A14 with display, sound,
   cameras, Wi-Fi, Bluetooth and USB-C working), and that it takes the Concept image plus one
   command.
2. Installing the Concept image next to Windows: where to download it, booting it from a USB
   stick in the USB-A port, the installer choices.
3. Getting a network for the install and the first run: that Wi-Fi does not work until setup has
   run, why, and the three options above.
4. Running `a14-setup.py install`, what it prints, reboot.
5. Checking the result with `status`; going back with `uninstall`.

## Tests

Tests run in their numbered order. All of them are unattended: none needs the owner at the laptop.

1. Unit tests in the workflow (`setup/test_a14_setup.py`, made-up data, no
   firmware, no network beyond a local test server): the checks refuse a wrong model, BIOS and
   distribution; the GRUB script lists A14 kernels newest first with the device tree and
   parameters; the manifest records and `uninstall` restores the previous state; a second
   `install` changes nothing.
2. On the lab A14 (already set up by hand): `install --dry-run` reports every step
   as in place or names the difference; nothing is written.
3. The test install (see Test install) replaces the lab A14's Linux with a fresh Concept install
   from the unchanged image, driven by keyboard, camera and SSH: it comes up over SSH on the
   Concept kernel, and Windows still boots from the firmware's boot menu (checked by the partition
   table and the boot entry, not by booting it). The frame of every installer screen is kept with
   the test results.
4. With the Pi bench providing the network (or a USB Ethernet adapter),
   `a14-setup.py install` runs to the end; after the reboot the A14 kernel is running and display,
   USB-C data, Wi-Fi, Bluetooth, both cameras, the sound card with the speaker gain ceiling, the
   keyboard backlight, the CPU cap and the charge limit work; the Concept kernel still boots from
   the menu.
5. `status` reports every step in place. `uninstall` and a reboot bring back the
   Concept kernel as the default with nothing of this script left except the running state; a
   second `install` sets it up again.
6. The same run with no network and the three files given on the command line
   reaches the same state.
