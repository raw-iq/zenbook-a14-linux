# Setting up Linux on the Zenbook A14

This guide gets you Ubuntu on the ASUS Zenbook A14 (UX3407NA) with the display, sound, both
cameras, Wi-Fi, Bluetooth and USB-C working. You install Ubuntu Concept 26.10 Snapdragon Edition
as it comes, then run one command from this repository: `setup/a14-setup.py install`. It adds the
A14 kernel built by this repository, its device tree and boot entry, the firmware, the sound
topology and mixer settings and the Wi-Fi country. The Concept kernel stays in the boot menu as a
fallback, and the script never touches Windows, the disk layout or disk encryption.

Without the script the Concept image boots, but the display, USB-C, the cameras, the headset,
sound and the Wi-Fi and Bluetooth board data are missing or wrong.

## Installing the Concept image

1. Download `stonking-desktop-arm64+x1e-20261113.iso` (or a later Concept 26.10 build) from
   [people.canonical.com/~platform/images/ubuntu-concept/](https://people.canonical.com/~platform/images/ubuntu-concept/).
2. Write it to a USB stick, as for any Ubuntu image.
3. Plug the stick into the A14's **USB-A** port. The USB-C ports do not work until the A14 kernel
   is installed. Start the laptop and pick the stick from the firmware's boot menu.
4. In the installer, choose to install Ubuntu **next to Windows** (or alongside it, in the free
   space) instead of erasing the disk, and keep the rest as you like. Ubuntu's
   [install tutorial](https://ubuntu.com/tutorials/install-ubuntu-desktop) walks through the
   installer's screens.

## Getting a network for the install and the first run

Wi-Fi does not work on the Concept image. The Wi-Fi chip's board data for the A14
(`variant=UX3407Q`) is missing from linux-firmware's `ath12k/QCC2072/hw1.0/board-2.bin`, so the
Wi-Fi driver refuses to start until `a14-setup.py` has installed the firmware. The installer can
need a network too: installing next to Windows can fail in its storage probe
([LP #2168963](https://bugs.launchpad.net/bugs/2168963)) until the clock has been set over a
network.

So for the install and the first run of the script, give the laptop a wired network on its USB-A
port, or bring the files with you:

- **The Pi test bench** of this repository ([pi-bench.md](pi-bench.md)), with network sharing
  on: the laptop reaches the internet through the Pi over the USB cable.
- **A USB Ethernet adapter** on the USB-A port (an AX88179 adapter on a USB 2.0 hub works in the
  Concept live session), or **USB tethering** from a phone.
- **No network:** download the three files on another computer and give them to the script on
  the command line:
  - the kernel: the `linux-image-*.deb` asset of the newest release of this repository
    (`--kernel FILE`),
  - the ASUS driver package: the URL is in the `PACKAGES` table of `firmware/a14-firmware.py`
    (`--firmware-package FILE`),
  - the sound topology source: `TOPOLOGY_URL` in `setup/a14-setup.py`
    (`--topology-source FILE`),
  - the `m4` and `7zip` packages for arm64 from Ubuntu 26.10's archive, which the Concept image
    lacks; install them first with `sudo apt install ./m4_*.deb ./7zip_*.deb`.

You also need this repository on the laptop: clone it once the network is up, or copy it over on
the USB stick.

## Running the setup

The script needs Python 3, `m4`, `alsatplg` (package `alsa-utils`), 7-Zip (package `7zip`),
`dracut` and GRUB. The Concept image has all of them except `m4` and 7-Zip, so install those two
while you have the wired network:

```
sudo apt install m4 7zip
```

If a program is missing, the first step names it. Then run:

```
sudo python3 setup/a14-setup.py install
```

It asks for your Wi-Fi country (two letters, such as `DE` or `US`) unless you give
`--wifi-country CC`; a later run keeps the country of the first. Run over SSH without a terminal
(no `ssh -t`), it cannot ask, so give `--wifi-country` there. With no network, add the three
files:

```
sudo python3 setup/a14-setup.py install --wifi-country DE --kernel linux-image-...deb \
    --firmware-package SOCPackage_...exe --topology-source 31eaaac....tar.gz
```

It prints one line per step:

1. **checks:** that this is a UX3407NA on arm64 with Ubuntu 26.10 and a BIOS new enough for the
   firmware; anything else is refused with the reason,
2. **kernel:** the A14 kernel package of the newest release, checked against the release's
   `SHA256SUMS`, installed with `dpkg`, and its device tree in `/boot/dtb-<release>`,
3. **boot entry:** nothing to install: Ubuntu's own GRUB script lists the A14 kernel with its
   device tree, and as the highest kernel version it is the top "Ubuntu" entry, the default.
   The Concept kernel stays under "Advanced options for Ubuntu",
4. **firmware:** `firmware/a14-firmware.py install` (see [firmware.md](firmware.md)),
5. **sound:** the A14 topology, built from `setup/topology/` (the upstream A14 file plus the
   headphone and headset microphone graphs) with the audioreach-topology includes, and the A14
   UCM files beside alsa-ucm-conf's,
6. **Wi-Fi:** the Wi-Fi country,
7. **initramfs and GRUB:** the new kernel's initramfs (checked to hold the DSP firmware) and
   `update-grub`, checked for the new entry and the Concept entry,
8. **manifest:** `/var/lib/a14-setup/manifest.json`, the list of everything it installed.

It ends with `done: reboot to start <release>`. Reboot; GRUB boots the A14 kernel, and the Concept
kernel is under "Advanced options for Ubuntu" in the menu.

To keep the battery from charging to 100 %, turn on "Preserve Battery Health" in Settings, Power;
the script leaves that choice to you.

Running `install` again changes nothing that is in place and says so per step. To see what it
would do without writing anything outside its cache, run `install --dry-run`.

## Checking and going back

```
sudo python3 setup/a14-setup.py status
```

prints each step as in place or names what is missing or changed, and the A14 kernel releases
installed.

```
sudo python3 setup/a14-setup.py uninstall
```

removes what the script installed (from its manifest), puts back any file it replaced, removes the
firmware with `a14-firmware.py uninstall`, removes the kernel packages it installed and rebuilds
GRUB, which makes the Concept kernel the default entry again. Run it on the Concept kernel: it
refuses while an A14 kernel is running. To boot the Concept kernel once, pick it under "Advanced
options for Ubuntu" in the menu, or run `sudo grub-reboot` with its entry and reboot.
