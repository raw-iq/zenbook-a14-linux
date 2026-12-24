# Pi bench image, USB gadget and updates

## Goal

1. A Raspberry Pi Zero 2 W image, built by a GitHub Actions workflow in this repository, that
   turns the Pi into a test bench controller for the Zenbook A14.
2. On its one USB data port the Pi presents a composite USB device: a keyboard, a removable drive
   backed by a file, a network link and a serial line, all at once.
3. One command on the Pi, `bench`, drives all four. A host reaches it over SSH, through Wi-Fi or
   the USB network.
4. A new bench image reaches the Pi over the network and replaces the running system without
   anyone taking the card out. An image that does not come up healthy is abandoned by itself: the
   Pi goes back to the image it ran before.
5. The Pi's settings (host name, user, SSH keys, Wi-Fi) survive every update and every re-flash,
   and can be changed over SSH without a re-flash; everything under `/srv/bench` survives every
   update.

Two words are used strictly: an **update** installs a new image over the network while the Pi
runs; a **re-flash** writes a whole image to the card in a card reader with `flash.py`.

This spec covers the image, the gadget and updates. The test system the drive boots, the boot
helper that reboots the laptop into it, firmware handling and result reporting are later specs
(see Later).

## Hardware

| Item | Use |
|---|---|
| [Raspberry Pi Zero 2 W](https://www.raspberrypi.com/products/raspberry-pi-zero-2-w/) | the bench controller |
| [Raspberry Pi 12.5W micro USB power supply](https://www.raspberrypi.com/products/micro-usb-power-supply/) (or any 5 V, 2 A charger with a short cable) | power into the **PWR IN** socket, so the Pi stays up when the laptop powers off |
| USB-A to micro-USB data cable with its VBUS wire cut | the laptop's USB-A port to the Pi's **USB** socket; the Pi's 5 V rail does not feed the laptop, and the laptop does not power the Pi |
| microSD card, 32 GB, high endurance | Pi OS, plus test images and logs |

## Cable

The cable's jacket is opened a few centimetres from the USB-A plug and only the VBUS wire is cut.
Wire colours are not reliable on cheap cables, so the cut is checked, not assumed: with the cable
between a host and the Pi and no supply on **PWR IN**, the host's `lsusb` shows nothing; with the
supply plugged in, the Pi appears (as `0a5c:2764 BCM2710 Boot` with no card, as the bench gadget
with the bench card). If the Pi appears without the supply, VBUS is still connected; if it does
not appear with the supply, a data wire is cut.

## Image

- **Base:** Raspberry Pi OS Lite, 64-bit, Debian trixie, built with
  [rpi-image-gen](https://github.com/raspberrypi/rpi-image-gen) (the Raspberry Pi tool that builds
  Raspberry Pi OS) and one layer of ours.
- **Build:** `.github/workflows/pi-image.yml` on `ubuntu-24.04-arm`, running rpi-image-gen in a
  Debian trixie arm64 container. Same branch rules as the kernel workflow: it runs on a push to any
  branch that changes `pi/` or the workflow, and by manual start. The documentation check (test
  17) runs on its own in `.github/workflows/docs.yml`, on a push to any branch that changes
  `docs/`, `pi/check-docs.py` or that workflow, so a change to a guide or an image builds no image. The artifact is the
  compressed image (`.img.xz`) and its SHA-256, kept 30 days, named
  `pi-bench-<branch>-<run number>`.
- **Layer** (`pi/layer/`): the packages it needs (`openssh-server`, `python3`, `wpasupplicant`,
  `rfkill`, `raspi-utils-core` for `vcgencmd`, `fdisk` and `dosfstools` for the first boot), the
  `bench` command, its systemd units, and the network setup: systemd-networkd with its DHCP server
  on the USB link, `wpa_supplicant@wlan0` on Wi-Fi, and `avahi-daemon` for mDNS on Wi-Fi so the
  Pi answers `<host name>.local`; systemd-resolved's own mDNS is off, because it took its own
  echoed announcement for a name conflict and renamed the Pi. `nftables` for network sharing.
  `git`, so the setup test install can check the git bundles of its laptop backup on the Pi.
  Nothing else from Raspberry Pi OS Desktop.
- **Kernel:** the image ships its own kernel instead of Raspberry Pi OS's, because the stock
  `dwc2` USB controller driver cannot send remote wakeup (see Remote wakeup): its gadget
  operations have no `.wakeup`, so a wakeup request returns `-EOPNOTSUPP`. It also never changes
  the gadget state when the host suspends the bus, so the UDC state reads `configured` while the
  host sleeps. The kernel is the Raspberry Pi kernel at the release the stock image ships
  (`rpi-6.18.y`, pinned to a commit in `pi/kernel/base`), configured with its 64-bit defconfig
  for this board (`bcm2711_defconfig`), with two patches in `pi/kernel/`:
  - `0001-usb-dwc2-gadget-report-the-suspended-state.patch` sets the gadget state to
    `suspended` when the host suspends the bus and back to the state before when the bus resumes.
  - `0002-usb-dwc2-gadget-add-remote-wakeup.patch` adds a `.wakeup` operation to the `dwc2`
    gadget: when the bus is suspended and the host has enabled remote wakeup, it brings the
    controller out of clock gating or partial power down, sets `DCTL.RmtWkUpSig` for 5 ms (USB
    2.0 section 7.1.7.7 allows 1 to 15 ms), clears it and returns the gadget state to the one
    before the suspend; otherwise it returns an error.

  The patches are written in kernel style with commit messages, so they can be sent upstream
  (each needs the sender's `Signed-off-by`). The workflow builds the kernel as a Debian package
  (`bindeb-pkg`) in the same run as the image. The image removes the stock kernel packages,
  installs the bench kernel package and holds it, so no upgrade replaces it, and copies its
  kernel, initramfs, device trees and overlays to the boot partition itself, because Raspberry
  Pi OS's copy hook handles only its own kernels (`*-rpi-v8`). `uname -r` is
  `<version>-v8-bench`.
- **Wi-Fi:** WPA2 with a password (PSK). A network that allows only WPA3 does not connect. The
  DHCP client identifies itself by its MAC address (`ClientIdentifier=mac`): the read-only root
  gets a new machine-id at every boot, and an identifier derived from it would get a new address
  each time.
- **No secrets in the image.** Wi-Fi network and password, the SSH public key, the user and the host
  name are set at flash time by `flash.py` (see Flashing). No Raspberry Pi Imager and no GUI
  application is involved. Password login over SSH is off; the user has no password; group `sudo`
  has passwordless sudo, because `bench` needs root and login is by key only.
- **Size:** the compressed image stays under 600 MB.

## Card layout

The card uses an MBR partition table (the Zero 2 W firmware boots from MBR), so partitions beyond
the first three sit in an extended partition:

| Partition | Content |
|---|---|
| 1, boot (vfat, 512 MB) | the firmware (`bootcode.bin`, `start*.elf`, `fixup*.dat`); `config.txt` and `tryboot.txt`; one directory per slot, `a/` and `b/`, each with that slot's kernel, initramfs, device trees, overlays and `cmdline.txt` |
| 2, settings (ext4, 32 MB, label `bench-settings`) | the Pi's settings; starts at the same sector in every layout this repository ever uses |
| 3, extended | holds 5 to 7 |
| 5, root A (ext4, 4 GiB) | slot A's root file system |
| 6, root B (ext4, 4 GiB) | slot B's root file system |
| 7, `/srv/bench` (ext4, rest of the card) | drive images, logs, updates |

- Each slot's `overlays/` holds a file named `README`. The Raspberry Pi firmware applies
  `os_prefix` to overlays only when that file exists; without it the slot starts without its
  overlays, and the USB port does not become a gadget.
- `config.txt` selects the current slot (`os_prefix=a/` and that slot's `cmdline`), and
  `tryboot.txt` the other one. Each slot's `cmdline.txt` names its own root partition by PARTUUID.
- A new card has the image in slot A and slot B empty; `tryboot.txt` is written only by an update.
- **Slot size:** both root slots are 4 GiB, fixed for the life of the layout, so every later image
  fits either slot. The image carries its root file system only as large as its contents;
  `flash.py` (for slot A) and `bench update install` (for the other slot) write it into the slot
  and grow it to fill the slot with `resize2fs`. The workflow warns when the root contents pass
  3 GiB and fails the build past 3.5 GiB. On a 32 GB card `/srv/bench` gets about 23 GB.
- The firmware files are shared by both slots. An update replaces them only when the new image's
  copies differ, and says so; a fault in new firmware is not covered by the fallback.
- **Read-only roots:** the running slot's root is mounted read-only with a RAM overlay over it from
  the very first boot, so writes to `/` go to RAM and are gone at the next boot, and a power cut
  cannot damage the root. The other slot is not mounted. Neither root is ever written except by
  `flash.py` and `bench update install`, which write a whole file system into a slot.

## Settings

The root file systems hold no settings, so either slot boots with the same identity.

- **Written by `flash.py`:** the settings partition is filled on the host that flashes the card:
  `settings.json` (host name, user, SSH public key, Wi-Fi country) and the Wi-Fi configuration
  (network and password), owned by root with mode 0600. No setting, and no password, is ever on the
  boot partition.
- **First boot:** a new card already boots on the read-only root with its overlay.
  `bench-firstboot` makes the SSH host keys on the settings partition if there are none, so the
  Pi's private host keys never exist on another computer, and grows `/srv/bench` to the end of the
  card. It writes nothing to the root.
- The settings partition is mounted read-only on `/etc/bench-settings`; it is remounted read-write
  only while `bench-firstboot` or `bench settings` writes to it.
- **Changing settings:** `bench settings` (see bench command) changes them on the running Pi over
  SSH. Each change remounts the partition read-write, writes a new file, `fsync`s it, renames it
  into place and remounts read-only, then applies the change at once without a reboot.
- **No lockout:** Wi-Fi networks are added, not replaced; the Pi keeps every network it knows and
  joins whichever is in range, so changing networks from a distance cannot cut it off. `bench
  settings` refuses to remove the network in use or the last SSH key. The USB network link from the
  laptop is a second way in when Wi-Fi is wrong.
- `bench-settings.service` applies the settings on every boot, into the overlay, before the
  network and SSH start: host name; the image's first user (UID 1000) renamed to the chosen name,
  with its `authorized_keys` (every key in the settings); host keys; Wi-Fi (every network in the
  settings).
- The host keys stay the same across updates and re-flashes, so SSH clients see the same host.
- The settings are not encrypted: anyone holding the card can read the Wi-Fi password, as on any
  Raspberry Pi OS card.

## Gadget

`bench gadget up` (run at boot by `bench-gadget.service`) creates one composite device through
configfs (`libcomposite`) and binds it to the Pi's USB controller (`dwc2` in peripheral mode,
`dtoverlay=dwc2,dr_mode=peripheral`). Vendor and product ID: the Linux Foundation's multifunction
composite gadget, `1d6b:0104`; product string `A14 bench`, serial number from the Pi's serial.

| Function | configfs | Host sees | Pi side |
|---|---|---|---|
| Keyboard | `hid.usb0`, boot-protocol keyboard report descriptor (8-byte reports), no interrupt OUT endpoint (LED reports arrive on endpoint 0) | a USB keyboard, usable in UEFI setup and boot menus | `/dev/hidg0` |
| Drive | `mass_storage.usb0`, one LUN, `removable=1`, `ro=0` | a removable USB disk; no medium until a file is loaded | backing file under `/srv/bench/drives/`; the loaded file is recorded in `/srv/bench/drive-loaded` and loaded again at `gadget up`, so it survives reboots and updates |
| Network | `ncm.usb0` | a USB network adapter (`cdc_ncm`) | `usb0`, address `10.42.0.1/24`; DHCP hands the host `10.42.0.2` with no gateway and no DNS, so the host's own routes are untouched, unless sharing is on (see Network sharing) |
| Serial | `acm.usb0` | `/dev/ttyACM0` | `/dev/ttyGS0`, held open at all times by `bench-serial.service` |

**Serial holder:** `bench-serial.service` (`bench serial hold`) keeps `/dev/ttyGS0` open and
appends what arrives to `/run/bench-serial.log`, capped at 1 MB. With the port closed, bytes the
host writes to it (ModemManager probes every new `ttyACM` with `AT` commands) fill the dwc2
controller's shared receive FIFO and stall every OUT endpoint, the network's included. The service
starts with the gadget, and `gadget down` stops it first, because removing the serial function
waits for the port to close.

**Remote wakeup:** the configuration's `bmAttributes` is `0xe0` (self-powered, remote wakeup),
so the host can arm the keyboard to wake it from sleep, as it does a USB keyboard. When the host
sleeps it suspends the bus and the UDC state reads `suspended`; a key written then never arrives.
`bench key` and `bench type` check the UDC state first: when it is `suspended` they request remote
wakeup by writing `1` to `/sys/class/udc/<udc>/srp` (which calls the controller's wakeup), wait up
to 10 s for the state to return to `configured` and stay there for 1 s, and then send the keys.
The state must hold, because a wakeup the host does not answer leaves the bus idle, and the
controller reports it suspended again within milliseconds. If the host does not wake,
they exit with one line of reason (the host has not armed the keyboard for wakeup, or the
controller cannot send it). `bench wake` does only the wakeup.

The gadget is started after `/srv/bench` is mounted. It stays bound when the host reboots, sleeps or is switched off; the host enumerates it
again by itself when it comes back. `bench gadget down` unbinds and removes it.

## Programs

Every program in `pi/` is Python 3, standard library only: `bench.py`, `bench-firstboot`, the
image check run by the workflow (`check-image.py`), the kernel build (`kernel/build.py`), `flash.py` and the test script.
Shell is used only where the tool running the file requires it: rpi-image-gen's hooks, and
`bench-overlay-init`, which runs as PID 1 before `/proc` is mounted.

## bench command

One Python 3 file (`pi/bench.py`, installed as `/usr/local/bin/bench`), standard library only.

The keyboard report descriptor is built from named HID items (Usage Page, Usage Minimum, Report
Size, Input and so on), one per line with a comment for each field of the report, not written as a
hex string. Its source is the boot-protocol keyboard descriptor of the USB HID specification (Device
Class Definition for HID 1.11, Appendix B.1), named in the code.

| Command | Action |
|---|---|
| `bench gadget up` / `down` | create and bind, or unbind and remove, the gadget |
| `bench key <name>...` | press and release each named key in turn: letters, digits, `enter`, `esc`, `tab`, `space`, `backspace`, `up`, `down`, `left`, `right`, `f1` to `f12`, `del`, and chords written with `+` (`ctrl+alt+del`). `--hold <ms>` holds each key; `--gap <ms>` waits between keys (defaults 50 and 100 ms). |
| `bench type <text>` | type a text string (US layout) |
| `bench wake` | wake a sleeping host by USB remote wakeup (see Remote wakeup); exits 0 at once if the host is awake |
| `bench drive load <file>` | present `<file>` as the drive's medium (the host sees a media change) |
| `bench drive eject` | remove the medium |
| `bench drive status` | the loaded file or none |
| `bench serial send <text>` / `bench serial read [--timeout s]` | write a line to `/dev/ttyGS0`, or read the lines that arrive from the holder's log |
| `bench net share on` / `off` / `status` | see Network sharing |
| `bench status` | gadget bound or not, the USB host connected or not (UDC state), the loaded drive file, the host's DHCP lease, the Pi's undervoltage and throttling flags (`vcgencmd get_throttled`), free space on `/srv/bench` |
| `bench settings show` | host name, user, SSH keys (as fingerprints), Wi-Fi networks and country; never a password |
| `bench settings wifi add <ssid>` | asks for the password at a hidden prompt (`ssh -t`) and adds the network |
| `bench settings wifi remove <ssid>` | removes a network; refuses the one in use |
| `bench settings key add <file>` / `bench settings key remove <fingerprint>` | adds or removes an SSH public key; refuses to remove the last one |
| `bench settings hostname <name>` | changes the host name |
| `bench update install <image.img.xz>` | see Updates |
| `bench update try` | see Updates |
| `bench update status` | see Updates |

Three subcommands are run by the image's services, not by hand: `bench settings apply`
(`bench-settings.service`), `bench serial hold` (`bench-serial.service`) and `bench update check`
(`bench-update-check.service`).

Exit code 0 on success, non-zero with one line of reason on failure (for example a key name it
does not know, or a write to `/dev/hidg0` with no host connected).

## Network sharing

`bench net share on` lets the laptop reach the internet through the Pi over the USB cable, for a
laptop whose own network does not work (the Concept image has no Wi-Fi until the A14 firmware is
installed, and the installer needs a network). Sharing is off by default and after every boot.

- **On:** the DHCP server on `usb0` also offers `10.42.0.1` as router and DNS server; the Pi
  forwards and masquerades traffic from `usb0` out through `wlan0` (one nftables table owned by
  `bench`) and answers DNS on `10.42.0.1` with systemd-resolved's stub listener. A host that renews
  its lease gets the gateway; `share on` says so.
- **Off:** the table is removed, forwarding is switched off and the DHCP server again offers no
  router and no DNS.
- `bench net share status` and `bench status` show whether sharing is on.

## Flashing

`pi/flash.py` writes the image to a microSD card on any Linux host with a card reader, run by the
owner in a terminal:

```
sudo python3 pi/flash.py --image pi-bench-<branch>-<run>.img.xz --device /dev/sdX \
    --hostname a14-bench --user <name> --ssh-key ~/.ssh/id_ed25519.pub --wifi-ssid <network>
```

- It checks the image against the `.sha256` file beside it. On a new card it asks for the Wi-Fi
  password with a hidden prompt (`getpass`). The password is never printed, logged or written
  anywhere except the card. `--ssh-key` is read as the user who ran `sudo`.
- It refuses a device that is not a removable USB or SD reader or is larger than 256 GB. Before
  writing it prints the device's model and size and asks the owner to type the device name to
  confirm.
- **Mounted partitions:** after the confirmation it unmounts the card's partitions itself
  (`udisksctl unmount`), since the owner has agreed to erase the card. If a partition is busy, it
  names the processes holding it (for example a file manager window) and asks the owner to close
  them and press Enter. A busy read-only mount may instead be detached with `umount -l`, since
  nothing writes through it; a busy read-write mount is always refused.
- **New card:** it writes the decompressed image (Python `lzma`), syncs, re-reads the partition
  table, mounts the settings partition and writes the settings files (see Settings), then
  unmounts. The boot partition is written only from the image.
- **Re-flash:** if the card already has a settings partition at the fixed start, with the label
  `bench-settings` and a valid `settings.json`, it writes every other part of the image, leaves the
  settings partition's sectors untouched, and asks no setting questions. It says which settings it
  kept (host name, user, Wi-Fi network; never the password). `--new-settings` writes a fresh
  settings partition and asks as on a new card.
- At the end it powers off the reader (`udisksctl power-off`), so the desktop does not mount the
  new card, and prints the next step: put the card in the Pi. It prints one line per step.
- `--wifi-country` defaults to the host's regulatory domain (`iw reg get`), else asks.
- A host that keeps a reader only for flashing can stop the desktop mounting anything in it with a
  udev rule (`UDISKS_IGNORE=1` for that reader); the guide mentions this, `flash.py` does not set it.

## Updates

The Raspberry Pi firmware's `tryboot` flag: `reboot '0 tryboot'` makes the next boot, and only
that boot, read `tryboot.txt` instead of `config.txt`. The flag is cleared before the firmware
starts, so a crash, hang or reset falls back to `config.txt`. The Raspberry Pi documentation
states that all models support it. The partition-level variant (`autoboot.txt`) is not used,
because the documentation does not confirm it for the Zero 2 W.

| Command | Action |
|---|---|
| `bench update install <image.img.xz>` | Checks the image against its `.sha256`. Reads the image's partition table; writes its slot A root into the other slot's root partition and its slot A boot files (kernel, initramfs, device trees, overlays) into the other slot's directory; sets that slot's `cmdline.txt` to its own root; writes `tryboot.txt` for that slot; checks the new root with `e2fsck -n`. Prints one line per step. Does not reboot. |
| `bench update try` | `reboot '0 tryboot'` after an `install`; refuses without one. |
| `bench update status` | The current slot, the image name and build of each slot (`bench-version` in each slot's directory), whether this boot is a tryboot, and the result of the last update. |

`bench-update-check.service` runs on every boot. On a tryboot
(`/proc/device-tree/chosen/bootloader/tryboot` is 1), it waits up to 120 s for: the gadget bound,
Wi-Fi up with an address, `sshd` listening, and `bench status` exiting 0. All pass: it commits by
rewriting `config.txt` to the new slot (write a new file, `fsync`, rename) and records success. Any
fails: it records the reason in `/srv/bench/update/last` and reboots normally, which boots the old
slot.

The hardware watchdog (`bcm2835_wdt`, systemd `RuntimeWatchdogSec=15`) resets a Pi that hangs in
the new slot; the reset clears the tryboot flag, so the old slot boots.

An update from the lab server is two commands: `scp` of the image and its `.sha256` into
`/srv/bench/update/`, then `ssh <pi> sudo bench update install ... && sudo bench update try`.
The GitHub runner on the Pi (see Later) will do the same from a workflow.

## Documentation

`docs/pi-bench.md`, titled "Pi test bench for the Zenbook A14", is written for someone who has not
seen this spec and addresses the reader directly:

1. Opening paragraph, before any hardware: the bench lets kernels and test images be tested on the
   laptop with no one at the desk. It can boot the laptop from a drive it serves, type into the
   firmware and boot menus, and stays reachable when the laptop's own network or disk is broken;
   a test never touches the laptop's own disk. Then one or two sentences on what works now (the
   gadget, `bench`, updates over the network) and what comes later (booting test images, the test
   cycle). The four USB functions follow as the means.
2. Parts, with product links.
3. Making the cable: where to open the jacket, which wire to cut, and the `lsusb` check from
   Cable. Images: the owner's photo of the cut cable, cropped and annotated
   (`docs/images/cable-vbus-cut.jpg`), and a drawing of the USB-A plug face with the four contacts
   named (`docs/images/usb-a-pinout.svg`).
4. Flashing: downloading the artifact with `gh run download`, finding the card's device with
   `lsblk`, the `flash.py` command, and what a re-flash keeps.
5. Wiring: a drawing of supply to **PWR IN** and the laptop's USB-A port to **USB** through the
   cable (`docs/images/wiring.svg`).
6. The `bench` commands, with one example each.
7. Updating the bench. Its opening says what it gives the reader: a new bench image goes onto the
   Pi over the network, and a bad one rolls itself back. Then the two commands and how to read
   `bench update status`.
8. Running the tests, and what each owner step involves.

Photos are the owner's own, with metadata stripped; no images are taken from product pages. The
drawings are SVG, made for this repository.

## Tests

The host is the Zenbook A14 itself, on its normal Linux, through its USB-A port, so the cable is
plugged once. Keyboard tests read the gadget's input device with `evtest --grab`, so no key reaches
the laptop's session.

Tests run in their numbered order. Each is marked **owner** (needs the owner's hands) or
**unattended**.

1. **Unattended.** The workflow runs the unit tests of `bench.py` (the keyboard descriptor equals
   the 63 bytes of HID 1.11 Appendix B.1; key names and chords give the right reports; the remote
   wakeup decision for each UDC state, against a faked `/sys/class/udc`; the update
   logic: reading an image's partition table, choosing the other slot, writing `config.txt` and
   `tryboot.txt`, the commit by rename, and the health check's decision for each failure; the
   settings: a change is written by rename, `show` prints no password, the two refusals) and of
   `flash.py` (against a faked `/sys/block` and mount table: it refuses a non-removable disk, a disk
   over 256 GB and a busy read-write mount; the settings files hold what was given, with mode 0600,
   and nothing is written to the boot partition beyond the image; the re-flash path never writes
   inside the settings partition's sectors). Then it builds the image on a push to the pull request
   branch; the run time, image size and root contents size are in the PR. The image has the
   partitions of Card layout, its kernel's release ends in `-bench`, and it holds no Wi-Fi password, SSH private key or user password, and its
   settings partition is empty (checked by mounting it in the workflow and searching; private-key
   blocks inside library source files, such as test vectors, are listed, not counted). Then
   `boot-test.py` boots slot A of the built image in QEMU's Raspberry Pi 3B machine with the
   image's kernel, initramfs and command line, and checks that `bench-overlay-init` made the RAM
   overlay the root and systemd started on it (QEMU's 3B machine stops in systemd's start-up with
   this kernel, so the check ends there).
2. **Owner.** Follow `docs/pi-bench.md` from a terminal: download the image, run `flash.py` and
   type the Wi-Fi password at its prompt, put the card in the Pi, connect the cable from the laptop's
   USB-A port to **USB** with no supply on **PWR IN**, then plug in the supply when the test script
   says so. The script checks the cable as in Cable: nothing on the laptop's `lsusb` before the
   supply, the Pi after it. Any step in the guide that is unclear or wrong is fixed in the guide.
3. **Unattended.** No file on the boot partition holds the Wi-Fi password; the SSH host keys are on
   the settings partition; slot A is current and slot B empty; the settings partition
   is mounted read-only and its files are mode 0600. The Pi reaches SSH over Wi-Fi within 90 s of
   `systemctl reboot` on the Pi. `/` is an overlay on RAM over the root partition, which is mounted
   read-only; `/srv/bench` is writable; a file written to `/` is gone after a reboot of the Pi.
4. **Unattended.** Within 60 s of `systemctl reboot` on the Pi, the laptop's `lsusb -v` shows
   `1d6b:0104 A14 bench` with HID, mass storage, CDC NCM and CDC ACM interfaces.
5. **Unattended.** `bench type hello` and `bench key enter` arrive as those key events; `bench key
   ctrl+alt+f2` arrives as one chord.
6. **Unattended.** With no medium the laptop sees a removable disk with no medium. `bench drive
   load` of a 1 GB file with a known pattern: the laptop reads it back from the block device with
   the same SHA-256 at 20 MB/s or more (the Zero 2 W's SD interface runs at 25 MB/s raw). `bench
   drive eject` then `load` of a second file: the laptop sees the new content without replugging. A
   write from the laptop changes the backing file.
7. **Unattended.** The laptop gets `10.42.0.2` by DHCP, keeps its Wi-Fi default route and DNS,
   pings `10.42.0.1` and reaches the Pi's SSH over the USB link. The Pi pings the laptop.
8. **Unattended.** A line written on the laptop's `/dev/ttyACM0` arrives through `bench serial
   read`, and `bench serial send` arrives on the laptop. Lines the laptop's ModemManager writes
   while probing the new port (`AT` commands) are ignored by the test, not counted as failures.
9. **Unattended.** The laptop reboots (`systemctl reboot` over SSH): once it is up again, tests 4
   and 7 pass without any action on the Pi.
10. **Unattended.** Update to a second build of the same branch: `bench update status` shows the
    new build in slot B and slot B current; the host key fingerprint, host name, user and Wi-Fi are
    the same as before; the laptop sees the gadget again. Time from `try` to committed is recorded.
11. **Unattended.** Update to a copy of the image in which `bench-gadget.service` is disabled (made
    by the test script on the lab server): the check fails on the gadget, the Pi reboots into the
    old slot within 5 minutes of `try`, and `bench update status` gives the reason.
12. **Unattended.** Update to a copy whose new slot `cmdline.txt` names a root partition that does
    not exist, so the kernel cannot mount root and panics: the watchdog or `panic=` resets it and
    the old slot boots within 4 minutes.
13. **Unattended.** Update back the other way (slot B to slot A) with a third build: it commits.
    Before this update, `bench settings key add` adds a second SSH key and `bench settings wifi add`
    adds a second network (a test network name, password given through the prompt on a
    pseudo-terminal); both apply without a reboot (the new key logs in, `wpa_cli list_networks`
    shows the network), and both are still there after the update. `bench settings key remove` of
    the last key and `wifi remove` of the network in use are refused. The test removes what it
    added.
14. **Unattended.** Files under `/srv/bench/drives/` and the loaded drive file are the same before
    and after tests 10 to 13.
15. **Unattended.** With sharing on and the laptop's Wi-Fi switched off for the test, the laptop
    renews its lease, gets `10.42.0.1` as its default route and DNS server, and downloads a 100 MB
    file from the internet through the Pi with a matching SHA-256. With sharing off and the lease
    renewed again, the laptop has no route through the Pi; with its Wi-Fi back on, its routes are
    as before the test. After a reboot of the Pi, sharing is off.
16. **Unattended.** The laptop's `lsusb -v` shows the gadget's configuration with `Remote Wakeup`,
    and its `power/wakeup` for the gadget reads `enabled`. The laptop is put to sleep
    (`systemctl suspend` over SSH); once `bench status` shows the host suspended, `bench key shift`
    wakes it: SSH answers within 60 s and the laptop's journal shows the resume. Then `bench wake`
    alone does the same. With the laptop awake, `bench wake` exits 0 and sends nothing.
17. **Unattended.** `docs/pi-bench.md` exists with every section listed in Documentation; every
    image it links exists; `exiftool` finds no camera make, model, GPS or date in any photo.
18. **Owner, then unattended.** The owner moves the card to the lab server's reader and runs
    `flash.py` again without `--new-settings`: it asks no questions and names the kept settings.
    Back in the Pi, it comes up with the same host key fingerprint, host name, user and Wi-Fi.

## Limitations

- Firmware files are shared by both slots; a bad firmware update is not rolled back.
- A power cut while `config.txt` is being renamed can leave the boot partition needing `fsck`; the
  rename is the only write that switches slots.

## Later

- **Test system:** a minimal arm64 root filesystem with the test suite and our kernel, built on
  GitHub (`mmdebstrap`) and smoke-tested in QEMU, assembled on the Pi into the drive image.
- **Boot helper and test cycle:** the A14's UEFI firmware boots a UEFI image on the gadget drive
  through a one-time boot entry (`efibootmgr --create-only`, then `BootNext`; checked on the lab
  A14 with a GRUB image that prints a marker and reboots). A small helper on the laptop's daily
  system that, when the bench asks, sets the one-time boot entry and reboots; runs only in a fixed night window and only on the
  charger; the watchdog recovers hangs; results come back over the USB network. It also installs a
  udev rule so ModemManager leaves the gadget's serial port alone.
- **Firmware on the Pi:** the firmware installer runs on the Pi to download and extract the ASUS
  files into the test images; they never go to GitHub.
- **Camera:** a Pi camera module aimed at the screen for firmware menus, GRUB and hangs.
- **Reporting:** results posted to the GitHub commit or pull request they belong to.
- **Self-hosted runner:** a GitHub Actions runner on the Pi (Linux arm64), so a hardware test job
  follows the build job in the same workflow, fetches the build as an artifact and reports in the
  run, with no other host in between. On a public repository it accepts only jobs from pushes and
  manual starts on this repository, never from pull requests from forks, and runs in the night
  window like the rest of the bench. Memory (512 MB) is the open point on a Zero 2 W.
