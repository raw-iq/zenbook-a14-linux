# Test image for the Zenbook A14

A new kernel for the Zenbook A14 (UX3407NA) can break sound, cameras, Wi-Fi or suspend, or freeze
the laptop hours after it booted. This guide shows how to run a fixed set of hardware checks and
freeze watches from the Pi bench overnight, without touching the laptop's disk, and how to read
what they found. It is for an A14 owner with the [Pi bench](pi-bench.md).

The laptop boots a small Linux system from the drive the Pi serves. The system runs from memory,
and the driver of the internal disk is switched off in it. The Pi runs the checks over the USB
network and keeps the results, the kernel log and the point the run has reached.

## Getting the image

You need the bench set up as in [its guide](pi-bench.md), the laptop running its own Linux with
the Pi's key allowed to log in and `sudo` without a password, and Secure Boot off.

1. On a computer with `gh` logged in to GitHub, inside a clone of this repository, download the
   newest image:

   ```
   run=$(gh run list --workflow test-image.yml --branch main --status success --limit 1 \
       --json databaseId --jq '.[0].databaseId')
   rm -rf ~/a14-test-image
   gh run download "$run" --name a14-test-image --dir ~/a14-test-image
   ```

   GitHub deletes the image 30 days after its build, and the download then fails. Start a fresh
   build, wait for it to end, and give the commands above again:

   ```
   gh workflow run test-image.yml --ref main
   sleep 10
   gh run watch --exit-status $(gh run list --workflow test-image.yml --branch main \
       --event workflow_dispatch --limit 1 --json databaseId --jq '.[0].databaseId')
   ```

2. Copy the image and this repository to the Pi, with your user name on the Pi:

   ```
   ssh <user>@a14-bench.local "sudo install -d -o <user> /srv/bench/a14 /srv/bench/image-test"
   git archive HEAD | ssh <user>@a14-bench.local tar -x -C /srv/bench/a14
   scp ~/a14-test-image/* <user>@a14-bench.local:/srv/bench/image-test/
   ```

3. The Pi logs in to the laptop with its own key. Print the public key and add it to
   `~/.ssh/authorized_keys` on the laptop:

   ```
   ssh <user>@a14-bench.local sudo python3 /srv/bench/a14/setup/test-install.py key
   ```

The user on the laptop must have the same name as the user on the Pi.

An image with another kernel comes from
`sudo python3 test-image/build.py --out DIR --kernel-deb FILE --dtb FILE` on an arm64 Ubuntu with
`mmdebstrap`.

## Firmware files

The sound, the battery readings and the A14's Wi-Fi board data need ASUS's firmware, which the
image does not hold. If [`a14-firmware.py`](firmware.md) has installed it on the laptop, copy it
to the Pi from there:

```
ssh <laptop> tar -c -C /lib/firmware updates | \
    ssh <user>@a14-bench.local tar -x -C /srv/bench/image-test
```

Without these files the checks that need them are skipped.

## Starting a run

On the Pi:

```
cd /srv/bench/a14/test-image
sudo python3 image-test.py prepare --image /srv/bench/image-test/a14-test-image.img.xz \
    --firmware /srv/bench/image-test/updates
sudo python3 image-test.py start
```

`prepare` is needed once for each image. Leave out `--firmware` if you have no firmware files. It
writes the Pi's key and the firmware into the Pi's copy of the image, so do not pass that copy on.

The laptop reboots, so save your work on it first. A systemd service on the Pi reboots it and does
the whole run, so the run goes on when the command ends, when your SSH session is lost, and after
the Pi was restarted.

| Option of `start` | Meaning |
|---|---|
| `--only NAMES` | only these steps, separated by commas, for example `--only boot,log,wifi` |
| `--boots N` | reboots in the `boots` step (10) |
| `--light MIN` | minutes of light load (60) |
| `--idle MIN` | minutes of doing nothing (60) |

`sudo python3 image-test.py status` shows the steps with their results so far.

## During a run

The laptop shows a text screen, with one line when a step starts and one with its result when it
ends. The times on it come from the Pi's clock. For `light` and `idle` the first line says when the
step should end. The laptop reboots several times, plays a tone on each speaker, sleeps a
few times and is quiet for long stretches. Leave the lid open and some light in the room for the
camera check. The laptop can run on its charger or on battery. A short press of the power button
does nothing; holding it still cuts the power.

The image limits the battery's charge to the values set on the laptop's own install, if there are
any and the image has the [firmware files](#firmware-files).

A run that has not ended goes on when you connect the laptop to the Pi again, also days later: the
Pi reboots the laptop into the image, with no question on the screen. Before you connect it, see
with `sudo python3 image-test.py status` on the Pi if a run is in progress (its last line then says
`ended not yet`), and end it with `sudo python3 image-test.py stop`.

During `light` and `idle` the screen normally does not change for hours. To see if the laptop runs,
press a letter key: if the letter shows on the screen, it runs.

| Step | What it checks |
|---|---|
| `boot` | the kernel, the system services and the number of CPUs |
| `log` | errors in the kernel log that `test-image/known-log.txt` does not list |
| `wifi` | a scan, and 10 s of traffic to the Pi over its Wi-Fi network |
| `audio` | a tone on each speaker, heard by the built-in microphones |
| `cameras` | a frame from the RGB camera, and an IR camera that reacts to its exposure and gain |
| `gpu` | 30 s of rendering with no GPU fault |
| `clock` | the hardware clock keeps the time over a reboot |
| `suspend` | joining Wi-Fi, 6 test suspends, then a real one ended by a Wi-Fi magic packet |
| `usb-wake` | a real suspend ended by the Pi's USB keyboard |
| `boots` | reboots, each back within 180 s |
| `light` | an hour of light desktop load with every CPU reporting |
| `idle` | an hour of nothing with every CPU reporting and the CPU clusters idling |

The laptop is put into a real suspend only when it is on Wi-Fi with wake by magic packet on and
answers the Pi over Wi-Fi, because nothing else is known to wake it. Otherwise that part is skipped.

## After a freeze

A screen that does not change is not a sign of a freeze. Press a letter key: if the letter shows on
the screen, the laptop runs and needs nothing.

If nothing shows, wait two minutes. The image resets the laptop itself about 40 s after a CPU stops
reporting. In the `suspend` and `usb-wake` steps wait six minutes, because the laptop can sleep for
up to five with the screen off.

If the laptop is still stuck, hold the power button until it is off, then press it again. It boots
the image, and the run goes on with the next step. There is no time limit, so this can wait until
the morning.

After 5 freezes or resets in one run the remaining steps are not run. The same goes for 5 starts in
a row that end before the image answers the Pi.

## Results

`sudo python3 image-test.py report` prints the summary of the last run, one line per step:

| Result | Meaning |
|---|---|
| `pass` | the check passed |
| `fail` | the check failed; the line gives the reason. `the heartbeat program ended` means that the image's own watch program stopped, not that the laptop froze |
| `skip` | the check could not run; the line names what was missing |
| `froze` | the laptop stopped during this step; the line says what ended the freeze, the CPUs that were stuck and whether the charger was connected |
| `reset` | the laptop restarted during this step with no freeze before it |
| `not run` | the run ended before this step |

The run's folder, `/srv/bench/image-test/<UTC time>/`, holds the details:

- `state.json`: every step with its numbers and, after a freeze, the end of the heartbeat and of
  the kernel log
- `kernel.log`: the kernel log of every boot, with the Pi's time
- `heartbeat.csv`: one line a second with the age of each CPU's last report, the battery, the
  charger and the hottest temperature
- `versions.json`: the image, the kernel, the BIOS and the Pi's image

## Going back

A run that has not ended goes on when the laptop is connected to the Pi again, also days later: the
Pi reboots the laptop into the image. `sudo python3 image-test.py status` shows if a run is in
progress, and `sudo python3 image-test.py stop` ends it.

At the end of a run the Pi ejects the drive, removes the boot entry it made, and the laptop boots
its own install. The boot order is as it was. `stop` ends a run early in the same way.

If the laptop is frozen or off when you give `stop`, the command says so after 10 minutes. The
drive is ejected by then, so the next power cycle starts the laptop's own install. The run stays in
progress on the Pi until the laptop answers and the boot entry is removed; `status` shows this.
You can give `stop` again at any time, and `start` works again once the run has ended.
