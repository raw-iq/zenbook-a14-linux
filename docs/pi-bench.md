# Pi test bench for the Zenbook A14

## What the bench is

The bench lets kernels and test images be tested on the Zenbook A14 without anyone at the desk. A
Raspberry Pi Zero 2 W, cabled to the laptop, can boot the laptop from a drive it serves, type into
the firmware and boot menus, and stays reachable when the laptop's own network or disk is broken.
A test never touches the laptop's own disk or its daily system. The USB gadget, the `bench`
command and updates of the Pi over the network work now; booting test images from the drive and
the unattended test cycle come later.

To the laptop the Pi is one USB device with four parts, which is how it does all this:

- a **keyboard**, which works in the UEFI setup and boot menus as well as in Linux;
- a **removable drive**, whose content is a file on the Pi and can be swapped without unplugging;
- a **network adapter**, which gives the laptop the address `10.42.0.2` and the Pi `10.42.0.1`,
  without touching the laptop's Wi-Fi routes or DNS;
- a **serial line**, `/dev/ttyACM0` on the laptop.

One command on the Pi, `bench`, drives all four. You reach the Pi over SSH, on Wi-Fi or over the
USB network. The Pi has its own power supply, so it stays up while the laptop reboots, sleeps or is
off, and the laptop finds it again by itself.

## Parts

| Part | Link |
|---|---|
| Raspberry Pi Zero 2 W | [raspberrypi.com: Raspberry Pi Zero 2 W](https://www.raspberrypi.com/products/raspberry-pi-zero-2-w/) |
| 5 V micro USB supply, 2 A or more | [raspberrypi.com: Raspberry Pi 12.5W micro USB power supply](https://www.raspberrypi.com/products/micro-usb-power-supply/) |
| microSD card, 32 GB, high endurance | [raspberrypi.com: Raspberry Pi SD cards](https://www.raspberrypi.com/products/sd-cards/), or any 32 GB high-endurance card |
| USB-A to micro USB data cable | any cable that carries data (not a charge-only cable); its VBUS wire gets cut, see below |
| A Linux computer with a microSD card reader | to write the card, with `git`, `gh` (logged in to GitHub) and Python 3 |

## Making the cable

The data cable must carry the USB data and ground but not the 5 V line (VBUS). Otherwise the
laptop powers the Pi and the Pi's supply feeds the laptop's port.

![The cable with its VBUS wire cut, a few centimetres from the USB-A plug](images/cable-vbus-cut.jpg)

1. Open the cable's jacket a few centimetres from the **USB-A** plug (the end that goes into the
   laptop), over about 2 cm. Pull back any foil or braid.
2. Find the four wires. VBUS is usually red, GND black, D+ green and D- white. The drawing shows
   which contact of the plug each one belongs to; if the colours are unusual, a continuity meter
   from the VBUS contact finds the right wire.
3. Cut only the VBUS wire, and keep its two ends apart (tape each end). Leave the other three
   intact. Tape the jacket closed.

![USB-A plug face with the four contacts: GND, D+, D-, VBUS](images/usb-a-pinout.svg)

Check the cut, with the Pi (with or without a card) cabled to a Linux computer and run `lsusb`
there:

- **No supply on the Pi's PWR IN:** `lsusb` shows no Raspberry Pi. If it shows one, VBUS is still
  connected.
- **Supply plugged in:** the Pi appears, as `0a5c:2764 BCM2710 Boot` with no card, or as
  `1d6b:0104` (the bench gadget) with the bench card. If nothing appears, a data wire is cut.

## Flashing

`pi/flash.py` writes the image to the card from a terminal; there is no GUI application. On a new
card it also writes the Pi's settings to a small settings partition on the card: the host name,
your user and SSH key, and the Wi-Fi network with its password, which it asks for at a hidden
prompt. Nothing of this goes on the boot partition.

1. Clone this repository (the URL is on its GitHub page, under **Code**), then, inside the
   clone, get the newest image built from the `pi-bench` branch (use the branch you are
   testing). `gh` finds the repository from the clone:

   ```
   cd zenbook-a14-linux
   git checkout pi-bench
   git pull
   run=$(gh run list --workflow pi-image.yml --branch pi-bench --status success --limit 1 \
       --json databaseId --jq '.[0].databaseId')
   rm -rf ~/pi-bench-image
   gh run download "$run" --dir ~/pi-bench-image
   ls ~/pi-bench-image/*
   ```

   `ls` shows the artifact's folder, `pi-bench-pi-bench-<run number>`, holding
   `pi-bench-pi-bench-<run number>.img.xz` and its `.sha256`.

2. Put the microSD card in the reader and find its device:

   ```
   lsblk -d -o NAME,TRAN,RM,SIZE,MODEL
   ```

   The card is the line with `RM` 1 (or a name starting with `mmcblk`) and the card's size, for
   example `sdb  usb  1  29.7G  Card Reader`.

3. Write the card, with your own user name, key file and Wi-Fi network name, and the device from
   step 2:

   ```
   sudo python3 pi/flash.py --image ~/pi-bench-image/*/pi-bench-*.img.xz --device /dev/sdb \
       --hostname a14-bench --user <your user name> --ssh-key ~/.ssh/id_ed25519.pub \
       --wifi-ssid '<Wi-Fi network name>'
   ```

   It checks the image against its `.sha256` and refuses a device that is not a removable USB or
   SD card reader or is larger than 256 GB. It shows the reader's model and size and asks you to
   type the device name again. Then it unmounts the card itself; if a window such as a file
   manager keeps a partition busy, it names it and asks you to close it. On a new card it takes
   the Wi-Fi country from the computer (`iw reg get`; `--wifi-country NO` sets it) and asks for
   the Wi-Fi password (WPA2; a network that allows only WPA3 does not connect). Use the public key
   of the computer you will run the tests from. The user on the Pi has no password: you log in
   with that key, and `sudo` needs no password.

4. When it prints `done`, it has powered the reader off. Put the card in the Pi.

**Re-flashing** a bench card keeps its settings: `flash.py` finds the settings partition, says
which host name, user and Wi-Fi network it keeps, asks nothing and leaves that partition untouched,
so the Pi comes back with the same identity and SSH host key. `/srv/bench` is kept as well.
`--new-settings` replaces the settings and asks as for a new card.

A computer that keeps a card reader only for flashing can stop the desktop mounting cards in it
with a udev rule that sets `UDISKS_IGNORE=1` for that reader; `flash.py` does not set it.

On its first start the Pi makes its SSH host keys on the settings partition and grows
`/srv/bench` to the rest of the card. It runs from a read-only root from the very first boot: `/`
is a RAM overlay, changes to it are gone at the next boot, and only `/srv/bench` and the settings
keep anything. The Pi answers SSH at `a14-bench.local`.

## Wiring

![Supply to PWR IN; the laptop's USB-A port to USB through the VBUS-cut cable](images/wiring.svg)

- The supply goes into **PWR IN**, the micro USB socket at the corner of the board.
- The cut cable goes from the laptop's USB-A port into **USB**, the micro USB socket next to it.

## The bench command

Run on the Pi, with `sudo` (it needs root); `bench --help` lists everything.

| Command | Example |
|---|---|
| `bench gadget up` / `down` | `sudo bench gadget up` (runs at boot) |
| `bench key <name>...` | `sudo bench key f2 down down enter`, `sudo bench key ctrl+alt+del` |
| `bench type <text>` | `sudo bench type 'hello world'` |
| `bench wake` | `sudo bench wake` (wakes a sleeping laptop; does nothing if it is awake) |
| `bench drive load <file>` | `sudo bench drive load test.img` (a file in `/srv/bench/drives/`) |
| `bench drive eject` | `sudo bench drive eject` |
| `bench drive status` | `bench drive status` |
| `bench serial send <text>` | `sudo bench serial send hello` |
| `bench serial read [--timeout s]` | `sudo bench serial read --timeout 30` |
| `bench net share on` / `off` / `status` | `sudo bench net share on` (see below) |
| `bench status` | `bench status` |
| `bench settings show` | `sudo bench settings show` (never shows a password) |
| `bench settings wifi add <ssid>` | `ssh -t <pi> sudo bench settings wifi add 'Second network'` (asks for the password) |
| `bench settings wifi remove <ssid>` | `sudo bench settings wifi remove 'Old network'` (not the one in use) |
| `bench settings key add <file>` | `sudo bench settings key add laptop.pub` |
| `bench settings key remove <fingerprint>` | `sudo bench settings key remove SHA256:L+2aji...` (not the last key) |
| `bench settings hostname <name>` | `sudo bench settings hostname a14-bench-2` |
| `bench update install <image.img.xz>` | `sudo bench update install /srv/bench/update/pi-bench-pi-bench-12.img.xz` |
| `bench update try` | `sudo bench update try` |
| `bench update status` | `bench update status` |

Key names: letters, digits, `enter`, `esc`, `tab`, `space`, `backspace`, `up`, `down`, `left`,
`right`, `f1` to `f12`, `del`, and `ctrl`, `shift`, `alt`, `super` in chords joined with `+`.
`--hold` and `--gap` set how long each key is held and the pause between keys, in milliseconds.

When the laptop sleeps, `bench key` and `bench type` wake it first, the way a USB keyboard does,
and then send the keys; `bench wake` only wakes it. `bench status` shows `host: suspended` while
the laptop sleeps. Waking takes up to 10 seconds and needs the laptop to allow wakeup from the
bench keyboard: Linux allows it for USB keyboards by itself (the bench's
`/sys/bus/usb/devices/<port>/power/wakeup` on the laptop reads `enabled`). If the laptop does not
wake, the command says so and exits with an error. A laptop that is switched off does not wake
this way.

`bench net share on` gives the laptop internet access through the Pi's Wi-Fi over the USB cable,
for when the laptop's own network does not work (for example a fresh system without the A14's
Wi-Fi firmware). The Pi then offers itself (`10.42.0.1`) as gateway and DNS server on the USB
link. The laptop picks that up when it renews its lease: with NetworkManager, activate the USB
connection again (`nmcli connection up '<connection>'`; `nmcli device` names it). `sudo bench net
share off` stops sharing, and the next renewal drops the route. Sharing is also off after every
reboot of the Pi.

## Updating the bench

A new bench image goes onto the Pi over the network, with the card staying in the Pi, and an
image that does not come up healthy rolls itself back. The Pi has two system slots, A and B: an
update writes the new image into the slot that is not running and boots it once. If the gadget,
Wi-Fi, SSH and `bench status` are all fine within two minutes, that slot becomes the current one;
if not, or if it hangs or panics, the Pi goes back to the slot it ran before. Settings and
`/srv/bench` are not touched.

From the computer that downloaded the image (step 1 of Flashing), with your user name:

```
scp ~/pi-bench-image/*/pi-bench-*.img.xz* <user>@a14-bench.local:/srv/bench/update/
ssh <user>@a14-bench.local "sudo bench update install /srv/bench/update/$(basename ~/pi-bench-image/*/pi-bench-*.img.xz) && sudo bench update try"
```

`install` prints one line per step and changes nothing about the running system; `try` reboots
into the new slot. Two or three minutes later:

```
ssh <user>@a14-bench.local bench update status
```

- `current slot`: `a` or `b`, the slot running now.
- `slot a` and `slot b`: the image name and commit in each slot, or `empty`.
- `pending`: an installed update not yet committed, or `none`.
- `last update`: `committed: slot b (...) is current`, or `failed:` with the reason (for example
  `gadget: not bound to a USB controller; back to slot a`).

The firmware files at the top of the boot partition are shared by both slots. `install` replaces
them only when the new image's copies differ and says so; a fault in new firmware is not rolled
back.

## Running the tests

The tests run from a computer (not the laptop or the Pi) that reaches the Pi and the laptop over
SSH, with key login and passwordless sudo on both. Tests 10 to 13 update the Pi to two builds
newer than the one on the card. Start them on GitHub and download both once they have finished:

```
gh workflow run pi-image.yml --ref pi-bench     # twice, the second after the first has finished
runs=$(gh run list --workflow pi-image.yml --branch pi-bench --status success --limit 2 \
    --json databaseId --jq '.[].databaseId')
rm -rf ~/pi-bench-updates
for r in $runs; do gh run download "$r" --dir ~/pi-bench-updates; done
```

Then, from a checkout of this repository, with the older of the two first:

```
python3 pi/bench-test.py --pi <user>@a14-bench.local --laptop <laptop host> --tests 2-16 \
    --images $(ls ~/pi-bench-updates/*/pi-bench-*.img.xz | sort -V)
```

Test 1 (the image build) and test 17 (this guide) run on GitHub. What the script needs from you:

- **Test 2** is the first with hands on the bench. Before starting the script: flash the card
  as above, put it in the Pi, cable the laptop's USB-A port to **USB**, and leave **PWR IN**
  empty. The script checks that the laptop sees nothing, then asks you to plug in the supply and
  press Enter. It then checks that the Pi appears on the laptop and waits for the first start to
  finish (up to 15 minutes).
- **Test 3** asks for the Wi-Fi password again at a hidden prompt, to check that no file on the
  boot partition holds it.
- **Tests 4 to 8** run by themselves: the Pi reboots once (test 3), the laptop briefly shows a
  keyboard, a disk and a network adapter in use. No key reaches the laptop's desktop: the keyboard
  test grabs the device.
- **Test 9** reboots the laptop. Leave it out (`--tests 2-8,10-16`) when the laptop is in use.
- **Tests 10 to 14** update the Pi four times (two good images, one with the gadget switched off,
  one that cannot mount its root) and need nothing from you. Test 13 adds a second Wi-Fi network
  under a test name and asks you for nothing: the script types a made-up password itself.
- **Test 15** switches the laptop's Wi-Fi off for a few minutes, turns sharing on and downloads
  100 MB through the Pi, then turns sharing off, switches the Wi-Fi back on and reboots the Pi.
  While the Wi-Fi is off the script reaches the laptop through the Pi; a timer on the laptop
  switches the Wi-Fi back on after 15 minutes whatever happens to the script.
- **Test 16** puts the laptop to sleep twice and wakes it from the Pi, once with `bench key shift`
  and once with `bench wake`. Leave it out when the laptop is in use.
- **Test 18** is a re-flash: move the card to the reader, run the `flash.py` line from Flashing
  again (it asks no questions and names the settings it keeps), put the card back, then run
  `python3 pi/bench-test.py ... --tests 18`.

If a step in this guide is unclear or wrong, report it so the guide gets fixed.
