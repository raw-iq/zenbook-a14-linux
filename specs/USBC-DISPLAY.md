# Zenbook A14 USB-C display

## Goal

1. A display on either USB-C port of the ASUS Zenbook A14 (UX3407NA), through DisplayPort
   alternate mode, works with the plug either way round. Turning the plug over must not reset
   the laptop (#10).
2. If the fix below does not stop the reset, the laptop's last kernel messages before it leave
   the laptop as they are written, so the next attempt starts from them.

With the plug one way round (`/sys/class/typec/port0/orientation` reads `normal`) the display
works. The other way round, the laptop resets with no kernel message and an empty pstore, right
after `xhci-hcd xhci-hcd.2.auto: remove`. With the orientation `unknown`, DP link training fails
(LTTPR, -110).

## Cause

The A14 device tree matches the other glymur boards (CRD, A16 and others): none has
orientation GPIOs, a retimer or a redriver on the Type-C lanes, and the orientation comes from
UCSI. The base already carries "Ignore Type-C orientation for Glymur DP mode".

`qmp_combo_typec_switch_set()` in `drivers/phy/qualcomm/phy-qcom-qmp-combo.c` keeps the last
orientation, starting at normal. A normal or none notification returns early, so the working
orientation never touches the PHY. A reverse notification on an initialised PHY powers the USB
side off and runs `com_exit` (resets asserted, pipe clock, clocks and regulators off), then
`com_init` and USB power on, without telling dwc3, while dwc3 is removing xHCI for the switch to
DP. A dwc3 register access with the pipe clock off is a likely cause of a reset with no log. A
none notification leaves the PHY in the normal orientation, which matches the link training
failures with the orientation unknown.

## Fix

A patch in `kernel/patches/` (written in this project) changes `qmp_combo_typec_switch_set()`:

- A change of orientation while the PHY is initialised reprograms the lane selection
  (`DP_COM_TYPEC_CTRL` port select and the USB3 PCS and DP settings that depend on it) without
  turning the PHY's clocks or regulators off and without asserting its resets.
- A none orientation does not count as normal: the next normal or reverse notification is
  applied.
- A `dev_dbg` line at the start and end of the function gives the old and new orientation and
  whether the PHY was reprogrammed (dynamic debug, off unless enabled).

If the patch cannot keep the PHY powered (the hardware needs the reset to change lanes), the
patch instead powers down and up only with dwc3's consent, and the build report says why.

## Kernel log capture

`tools/netconsole.py`, Python 3 standard library only, runs on the Pi bench:

- `netconsole.py listen [--port 6666]` writes each UDP message from the laptop to
  `/srv/bench/netconsole/<UTC date>.log` with the Pi's receive time.
- `netconsole.py arm` sets up `netconsole` on the laptop over SSH (as `load/load-test.py` reaches
  it, at `10.42.0.2`): the `netconsole` module with its dynamic configfs target sending to the
  Pi's address on the bench USB network (the A14's USB-A port, which does not take part in the
  Type-C switch), at `loglevel 8`. It also enables the patch's dynamic debug lines. Nothing is
  written to the laptop's boot configuration; a reboot clears it.

Netconsole does not carry a kernel panic on this laptop: in two test panics (one with the
crash kernel loaded, one without) no line reached the Pi, though the USB link stayed up until
the reboot. The plug reset leaves no panic message either (it is a hardware reset with an empty
pstore), so the lines that matter are the ordinary messages before it, which netconsole does
carry.

Netconsole's UDP messages can arrive out of order: in a 200-line burst, two runs of lines
arrived interleaved (`67 68 80 69 70 81 ...`), while their kernel timestamps were in write
order. The kernel timestamp at the start of each line, not the receive order, gives the order
of events; a reader sorts on it.

## Tests

Tests run in their numbered order.

1. **Unattended.** Unit tests for `tools/netconsole.py` (made-up packets, no network).
2. **Unattended.** The kernel workflow builds the branch with the patch.
3. **Unattended.** On the laptop, booted once into the branch kernel with `grub-reboot`:
   `netconsole.py arm`, then a line written to `/dev/kmsg` and 200 lines written in one burst
   all arrive in the Pi's log within 2 s, and sorted by their kernel timestamps they are in the
   order they were written. The laptop returns to its released kernel
   afterwards.
4. **Owner.** In the owner session, on the branch kernel with netconsole armed: a USB-C
   DisplayPort dock with a monitor is plugged into port 0 the normal way, then the other way,
   then the same on port 1. No tool on the bench can turn a USB-C plug over. After each plug,
   an unattended check reads the port's orientation and partner, `card*-DP-*` status and modes,
   the kernel log for link training, vblank and frame done errors and the patch's debug lines,
   and `lsusb` for the dock's hubs. Pass: the monitor shows the desktop in all four cases and
   the laptop does not reset. A reset keeps its last lines in the Pi's netconsole log, and
   the issue gets them.
5. **Owner.** The dock is left plugged in reversed and the laptop is rebooted (no hands needed
   after the plug): the display comes up at boot. This separates the boot path from the
   switch at runtime.
