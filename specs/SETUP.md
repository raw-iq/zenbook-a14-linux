# Zenbook A14 setup

## Goal

1. One command, run once after a normal install of Ubuntu Concept 26.10 Snapdragon Edition on the
   ASUS Zenbook A14 (UX3407NA), turns it into a working A14 system: the A14 kernel from this
   repository, its device tree and boot entry, the firmware and sound. Without it the Concept
   image boots, but the display, USB-C, cameras, headset, sound, Wi-Fi board data and Bluetooth
   board data are missing or wrong.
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
| `a14-setup.py uninstall` | Remove what this script installed (from its manifest), uninstall the firmware with `a14-firmware.py uninstall`, rebuild GRUB, which makes the Concept kernel the default entry again. Kernel packages installed by this script are removed too. Refuses with one line of reason while an A14 kernel is running: boot the Concept kernel first. |

Options for a laptop without network: `--kernel FILE` (a `linux-image` package built by this
repository's kernel workflow), `--firmware-package FILE` (passed to `a14-firmware.py` as
`--package`), `--topology-source FILE` (the audioreach-topology source archive). `--wifi-country
CC` sets the Wi-Fi regulatory domain (two letters). Without it, the country an earlier run set is
kept; if there is none, it is asked on a terminal. `--cache DIR` as in the
firmware script.

## Steps

1. **Checks:** DMI product `UX3407NA`, `arm64`, Ubuntu 26.10, running as root, BIOS at least the
   firmware package's minimum; a Wi-Fi country, from `--wifi-country`, an earlier run or the
   terminal (with no terminal, such as over SSH without `-t`, it refuses and names
   `--wifi-country`). Refuses anything else with one line of reason, before anything is written.
2. **Kernel:** download the `linux-image` package of the newest release of this repository's
   kernel workflow (see Kernel releases), or take `--kernel`; check its SHA-256 against the
   release's; install it with `dpkg -i`. Copy the release's A14 device tree to
   `/boot/dtb-<release>`.
3. **Boot entry:** nothing to install. Ubuntu's `10_linux` lists the A14 kernel and adds its
   `devicetree` line from `/boot/dtb-<release>`; the A14 kernel needs no parameters beyond the
   Concept's own. `10_linux` makes the highest kernel version the default, and the A14 kernel
   (7.4 or later) sorts above the Concept 26.10 kernel (7.3). The Concept kernel stays in
   "Advanced options for Ubuntu".
4. **Firmware:** `a14-firmware.py install` (with `--package` if given).
5. **Sound:** build the A14 topology `GLYMUR-ASUS-Zenbook-A14-UX3407NA-tplg.bin` from
   `setup/topology/GLYMUR-ASUS-Zenbook-A14-UX3407NA.m4` (the upstream A14 file plus the headset
   graphs, see specs/HEADSET.md), with the includes of
   [linux-msm/audioreach-topology](https://github.com/linux-msm/audioreach-topology) at a commit
   pinned in the script (source archive downloaded and checked by SHA-256, or
   `--topology-source`), with `m4` and `alsatplg`, into `/lib/firmware/updates/qcom/glymur/`.
   Install the A14 UCM files (from `setup/ucm/`) beside `alsa-ucm-conf`'s files without changing
   any package file. The speaker gain ceiling is in the kernel, not here.
6. **Wi-Fi:** the regulatory domain (`options cfg80211 ieee80211_regdom=<CC>`).
7. **Initramfs and GRUB:** rebuild the initramfs of the new kernel with dracut (it must hold the
   DSP firmware; checked with `lsinitrd`), then `update-grub`, then check that
   the first entry is the new A14 kernel and the Concept entry is still there.
8. **Manifest:** `/var/lib/a14-setup/manifest.json` lists every file installed, every package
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

- The Pi test bench's USB network with sharing on (`bench net share on`, see
  [PI-BENCH.md](PI-BENCH.md)): the laptop reaches the internet through the Pi over the USB-A
  cable.
- A USB Ethernet adapter on the USB-A port (an AX88179 adapter on a USB 2.0 hub worked in the
  Concept live session), or phone USB tethering.
- No network: the three files downloaded on another computer and given with `--kernel`,
  `--firmware-package` and `--topology-source`, plus the `m4` and `7zip` packages (`.deb`), which
  the Concept image lacks, installed with `apt install ./<file>.deb` before setup.

## Kernel releases

The setup script downloads the kernel without a GitHub token, so the kernel workflow publishes
builds of `main` as GitHub Releases (see the change to [KERNEL-BUILD.md](KERNEL-BUILD.md)): tag and
title are the release name, assets are the `linux-image` package, the A14 device tree and a
`SHA256SUMS` file. Builds of other branches stay workflow artifacts.

## Test install

The test install puts a fresh Concept install on the lab A14 with nobody at the laptop. It
replaces the laptop's Linux and keeps Windows. It checks the result of an install, not the
installer's screens. It runs on the Pi bench, which has everything it needs: the drive serves the
Concept image, the keyboard types the few commands that start SSH in the live session, network
sharing gives the laptop a network (see Network during setup), and SSH reaches the laptop over the
USB link at `10.42.0.2`. No other computer takes part.

`setup/test-install.py`, one Python 3 file, standard library only, runs on the Pi from a copy of
this repository under `/srv/bench`. It takes no credential files; every credential comes from what
the Pi and the laptop already hold. The Pi's own SSH key lives in `/srv/bench/test-install/`
(the Pi's root is a RAM overlay); `test-install.py key` makes it and prints its public key, which
goes into the laptop's `~/.ssh/authorized_keys` once, before step 1.

- **User name and SSH keys:** from the Pi's settings partition (the bench user's name and every SSH
  key in the settings), plus the Pi's own SSH public key, so the Pi reaches the new install.
- **Password:** the user password hash from the laptop's recorded installer configuration (step
  1), so the laptop's login password stays the same.
- **Wi-Fi:** the networks and passwords from the Pi's settings partition, written into the new
  install as NetworkManager profiles (`/etc/NetworkManager/system-connections/`, mode 0600), so
  the laptop joins Wi-Fi by itself once setup has installed the firmware.

Passwords and hashes go to the laptop on SSH's standard input, never in a command line, and are
never printed or logged.

1. Back up the laptop to `/srv/bench/backup/<date>/` on the Pi, since the wipe deletes it: the
   paths given with `--backup` (repeatable) as one tar archive; for each git repository given with
   `--bundle`, the branches that exist on none of its remotes as a git bundle; the lab settings
   files (see Not in setup); and `/var/log/installer/`, whose `autoinstall-user-data` is the
   recorded configuration; and the SSH host keys. The archive and the recorded configuration are
   mode 0600. The script checks each archive with `tar -t`, and each bundle with `git bundle
   verify` on the Pi, in a scratch repository holding the bundle's prerequisite commits fetched
   from the repository's remote without their trees (`--depth 1 --filter=tree:0`; a full kernel
   tree does not fit the Pi's memory). Then record the partition table and turn on network sharing.
   The run's log is kept on the Pi beside the backup.
2. Download the Concept image named in Starting point to `/srv/bench/drives/` and check it against
   the SHA-256 pinned in the script (the image directory publishes no checksums, so the pin is
   taken from the first download and changes only with the image name). Make the `--backup`
   archive again, since the laptop kept working after step 1. Load the image as the bench
   drive. On the laptop, add a one-time boot entry for the drive's `\EFI\BOOT\BOOTAA64.EFI`
   (`efibootmgr --create-only`, then `BootNext`; Secure Boot is off on the lab A14) and reboot.
3. The live session is up when the laptop takes its DHCP lease on the USB link. Then the bench
   keyboard switches to a text console (Ctrl+Alt+F3; keys typed into the desktop can land in the
   installer's window), logs in as the live user, which has no password, and types the commands
   that install and start an SSH server with the Pi's key. `openssh-server` is installed
   non-interactively and keeps the image's locally modified `sshd_config`; the console sends the
   result over the bench's serial line. SSH answering shows the typing worked; if it does not
   answer within 2 minutes, the script types the commands again, at most three times.
4. Over SSH, check that the partition table is the recorded one, then delete the old Linux
   partitions (`/boot` and the LUKS volume with the LVM root) and nothing else. The EFI system
   partition, Windows and the vendor partitions stay as they are.
5. Run the Concept installer over SSH with an autoinstall configuration: the recorded one from
   step 1, with the storage changed to one ext4 root in the free space, no encryption, and the EFI
   system partition kept and not formatted. Every other partition is `preserve: true`. The
   running installer (its server listens on a local socket in the live session) takes the
   configuration section by section and has no late commands. The script posts the locale,
   keyboard, time zone and source first (the installer examines the disks only once a source is
   chosen), waits until the installer's own disk probe no longer shows the deleted partitions,
   then posts storage, identity, SSH, codecs, drivers and updates, marks the other sections
   configured and confirms. Once the installer reports it done, the script runs the late commands
   itself over SSH in the new root and reboots the live session. If this does not work on the
   image, the script instead adds the configuration as `autoinstall.yaml` to a copy of the image
   with `xorriso` (then added to the Pi image) and boots that copy in step 2.
6. The late commands install the SSH server with the keys and put back the lab settings (see Not in
   setup). The live session's reboot stops at "Please remove the installation medium, then press
   ENTER": once the laptop is off the USB network, the script ejects the bench drive and presses
   Enter. Then wait for SSH on the new install (default 60 min), put back the SSH host keys from
   step 1 and restart the SSH server (so clients that knew the laptop still trust it), write the
   Wi-Fi profiles, eject the bench drive, remove the one-time boot entry if it is still there, and
   check: the Concept kernel is running, Windows is still in the firmware's boot list and its
   partitions are unchanged.
7. Put back the paths given with `--restore` (repeatable, each one of the `--backup` paths) from
   the step 2 archive onto the new install, owned by the user.

## Not in setup

The lab settings of the test laptop stay out: watchdog and panic parameters, passwordless sudo,
masked suspend. The test install puts these back. The lab's GRUB setting (`GRUB_DEFAULT=saved`)
is not put back: the new install boots setup's default, the newest A14 kernel, as a user's
laptop would, and test kernels are booted once with `grub-reboot`.

The battery charge limit is the user's choice, made in GNOME Settings (Power, "Preserve Battery
Health"), which sets `charge_control_start_threshold` and `charge_control_end_threshold` through
UPower.

## Later

- **CPU clock under full load.** The community image
  [kernelzeroday/zenbook-a14-x2-debian](https://github.com/kernelzeroday/zenbook-a14-x2-debian)
  reports instant resets under full load at full clocks, cause unknown, and caps the CPU at
  2.2 GHz. Nothing has been seen on this laptop, and setup installs no cap. To be tested with
  sustained CPU and GPU load on AC and on battery, the watchdog recovering a hang.

## Documentation

`docs/setup.md`, titled "Setting up Linux on the Zenbook A14", addresses the reader directly:

1. Opening paragraph: what the reader ends up with (Ubuntu on the A14 with display, sound,
   cameras, Wi-Fi, Bluetooth and USB-C working), and that it takes the Concept image plus one
   command.
2. Installing the Concept image next to Windows: where to download it, booting it from a USB
   stick in the USB-A port, and the choices that differ from a plain install (next to Windows,
   in the free space); for the installer's screens it links Ubuntu's own install tutorial.
3. Getting a network for the install and the first run: that Wi-Fi does not work until setup has
   run, why, and the three options above.
4. Running `a14-setup.py install`, what it prints, reboot.
5. Checking the result with `status`; going back with `uninstall`.

## Tests

Tests run in their numbered order. All of them are unattended: none needs the owner at the laptop.

1. Unit tests in the workflow (`setup/test_a14_setup.py`, made-up data, no
   firmware, no network beyond a local test server): the checks refuse a wrong model, BIOS and
   distribution; with no terminal and no `--wifi-country` on a laptop without a country set,
   `install` refuses in step 1 and writes nothing; the manifest records and `uninstall` restores the previous state; a second
   `install` changes nothing.
2. On the lab A14 (already set up by hand): `install --dry-run` reports every step
   as in place or names the difference; nothing is written.
3. The test install (see Test install) replaces the lab A14's Linux with a fresh Concept install: it comes up over SSH on the Concept kernel, and Windows still boots
   from the firmware's boot menu (checked by the partition table and the boot entry, not by
   booting it).
4. With the Pi bench providing the network (or a USB Ethernet adapter),
   `a14-setup.py install` runs to the end; after the reboot the A14 kernel is running and display,
   USB-C data, Wi-Fi, Bluetooth, both cameras, the sound card with the speaker gain ceiling, the
   keyboard backlight work; the A14 entry has the `devicetree` line and no `arm64.nopauth`; the
   Concept kernel still boots from the menu.
5. `status` reports every step in place. `uninstall` refuses on the A14 kernel; booted once
   into the Concept kernel with `grub-reboot`, `uninstall` and a reboot leave the Concept kernel
   as the default with nothing of this script left except the running state; a
   second `install` sets it up again.
6. The same run with no network and the three files given on the command line
   reaches the same state.
