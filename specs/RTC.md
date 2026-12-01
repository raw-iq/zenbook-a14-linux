# Zenbook A14 real-time clock

## Goal

The ASUS Zenbook A14 (UX3407NA) knows the time at boot without a network: the kernel sets the
system clock from the PMIC's real-time clock to the right date, so logs, file times and the
journal are right from the first line (#11). The RTC reads 1970 at every boot, and every boot's
journal starts at 2026-10-02 (systemd's saved clock) until network time corrects it.

## Cause

The PMK8850 RTC is a counter the firmware never sets; on Windows machines the offset to the real
time lives elsewhere. The A14 device tree gives `rtc-pm8xxx` no offset (`&pmk8850_rtc` has only
`qcom,no-alarm`), so the kernel reads the bare counter. The UEFI variable method
(`qcom,uefi-rtc-info`) does not work on the glymur ASUS machines: their firmware has no RTCInfo
variable, and it was removed from the A16 (37e8a61bf721) for that reason.

## Fix

A device tree patch in `kernel/patches/`, written in this project after the ThinkPad T14s
change already in the base ("mahua-t14s: store the RTC offset in SDAM", 6bc8bf95a5c5): the
last word of PMK8850 SDAM 2 (offset 0xbc, 4 bytes), which the firmware does not use, becomes an
nvmem cell `rtc_offset`, and `&pmk8850_rtc` uses it as its `offset` cell. `rtc-pm8xxx` adds the
stored offset when it reads the time and stores a new one when the time is set. The offset
belongs to Linux; Windows and UEFI do not read it, and Windows does not change the counter, so
it stays valid across dual boots. No config change: `NVMEM_SPMI_SDAM` and `RTC_DRV_PM8XXX` are
modules and `RTC_HCTOSYS` is on.

## Tests

Tests run in their numbered order. All are unattended.

1. **Unattended.** The kernel workflow builds the branch with the patch.
2. **Unattended.** On the laptop, booted once into the branch kernel with `grub-reboot`, with the
   network on: once `timedatectl` reports the clock synchronised, `hwclock --systohc`; then
   `hwclock -r` is within 2 s of the Pi's clock.
3. **Unattended.** Without a network: Wi-Fi blocked with `rfkill` and network sharing off on the
   Pi (the bench USB link stays up for SSH), the laptop rebooted once more into the branch
   kernel with `grub-reboot`. On that boot, the kernel log's "setting system clock to" line
   shows the current date, `date +%s` is within 60 s of the Pi's, and the journal's first entry
   is not 2026-10-02. Wi-Fi is unblocked afterwards (`rfkill` state survives a reboot).
4. **Unattended.** Booted back into the released kernel: it has no offset cell, so it reads the
   bare counter again, and nothing else changes. The laptop stays on the released kernel.
