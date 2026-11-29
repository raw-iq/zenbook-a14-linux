#!/bin/bash
# Mounts the three partitions of a built bench image read-only and checks
# them: the layout, the bench files, and that the image holds no Wi-Fi
# password, SSH private key or user password. Needs root (loop mounts).
#
#   check-image.sh <image.img>

set -eu

img=$(realpath "$1")
mnt=$(mktemp -d)
fail=0

bad() {
   echo "FAIL: $*"
   fail=1
}

ok() {
   echo "ok: $*"
}

cleanup() {
   for p in bench boot root; do
      mountpoint -q "$mnt/$p" && umount "$mnt/$p"
   done
   rm -rf "$mnt"
}
trap cleanup EXIT

# Loop device nodes: a container's /dev only holds those present at its start.
[ -e /dev/loop-control ] || mknod /dev/loop-control c 10 237
for i in $(seq 0 31); do
   [ -e "/dev/loop$i" ] || mknod "/dev/loop$i" b 7 "$i"
done

echo "== partitions"
sfdisk -d "$img"
mapfile -t parts < <(sfdisk -J "$img" | python3 -c '
import json, sys
for p in json.load(sys.stdin)["partitiontable"]["partitions"]:
    print(p["start"], p["size"], p["type"])
')
[ "${#parts[@]}" = 3 ] || bad "${#parts[@]} partitions, not 3"
types=""
i=0
for name in boot root bench; do
   read -r start size type <<< "${parts[$i]}"
   types="$types $type"
   mkdir -p "$mnt/$name"
   mount -o loop,ro,offset=$((start * 512)),sizelimit=$((size * 512)) "$img" "$mnt/$name"
   echo "$name: $((size * 512 / 1048576)) MiB, $(findmnt -n -o FSTYPE "$mnt/$name")"
   i=$((i + 1))
done
[ "$types" = " c 83 83" ] && ok "partition types$types" || bad "partition types$types, not c 83 83"

boot=$mnt/boot
root=$mnt/root

echo "== bench files"
for f in usr/local/bin/bench usr/local/sbin/bench-firstboot usr/local/sbin/bench-overlay-init; do
   [ -x "$root/$f" ] && ok "/$f" || bad "/$f missing or not executable"
done
for unit in sysinit.target.wants/bench-gadget.service multi-user.target.wants/bench-firstboot.service \
   multi-user.target.wants/wpa_supplicant@wlan0.service; do
   [ -L "$root/etc/systemd/system/$unit" ] && ok "enabled: $unit" || bad "not enabled: $unit"
done
# Raspberry Pi Imager's first-boot script renames the user with UID 1000.
first=$(awk -F: '$3 == 1000 { print $1 }' "$root/etc/passwd")
[ -n "$first" ] && ok "first user (UID 1000): $first, groups: $(grep -E "^[^:]*:[^:]*:[^:]*:(.*,)?$first(,|$)" "$root/etc/group" | cut -d: -f1 | tr '\n' ' ')" ||
   bad "no user with UID 1000"
[ -d "$mnt/bench/drives" ] && ok "/srv/bench/drives" || bad "/srv/bench/drives missing"
grep -q '^dtoverlay=dwc2,dr_mode=peripheral' "$boot/config.txt" && ok "config.txt: dwc2 peripheral" ||
   bad "config.txt has no dtoverlay=dwc2,dr_mode=peripheral"
cmdline=$(cat "$boot/cmdline.txt")
echo "cmdline.txt: $cmdline"
sig=$(sfdisk --disk-id "$img" | sed 's/^0x//')
grep -qw "root=PARTUUID=$sig-02" <<< "$cmdline" && grep -qw rw <<< "$cmdline" &&
   ok "cmdline.txt: root=PARTUUID=$sig-02 rw" || bad "cmdline.txt: no root=PARTUUID=$sig-02 or no rw"
echo "fstab:"
cat "$root/etc/fstab"
grep -q "^PARTUUID=$sig-01 .* /boot " "$root/etc/fstab" && grep -q "^PARTUUID=$sig-03 .* /srv/bench " "$root/etc/fstab" &&
   ok "fstab: /boot and /srv/bench" || bad "fstab does not mount /boot and /srv/bench by PARTUUID=$sig"
python3 -c 'import sys; compile(open(sys.argv[1]).read(), sys.argv[1], "exec")' "$root/usr/local/bin/bench" &&
   ok "bench compiles" || bad "bench does not compile"

echo "== secrets"
# SSH private keys: no host keys (made on the Pi at first boot), no key file anywhere.
hostkeys=$(find "$root/etc/ssh" -name 'ssh_host_*' | wc -l)
[ "$hostkeys" = 0 ] && ok "no SSH host keys in /etc/ssh" || bad "$hostkeys SSH host key files in /etc/ssh"
# A key file starts with the PEM or OpenSSH header. Library test vectors carry
# such blocks inside source code (pycryptodome's SelfTest); they are listed, not
# counted.
keys=""
vectors=0
while IFS= read -r f; do
   if head -c 4096 "$f" | grep -v '^[[:space:]]*$' | head -n 1 | grep -q -e '-----BEGIN [A-Z ]*PRIVATE KEY-----'; then
      keys="$keys $f"
   else
      vectors=$((vectors + 1))
      echo "test vector in source: ${f#"$mnt"}"
   fi
done < <(grep -rlIs -e '-----BEGIN [A-Z ]*PRIVATE KEY-----' "$boot" "$root" "$mnt/bench" || true)
[ -z "$keys" ] && ok "no private key file on any partition ($vectors source files with test vectors)" ||
   bad "private key files:$keys"

# User passwords: every account locked or without a password.
hashes=$(awk -F: '$2 ~ /^\$/ { print $1 }' "$root/etc/shadow")
[ -z "$hashes" ] && ok "no password hash in /etc/shadow" || bad "password hashes for: $hashes"
custom=""
for f in userconf userconf.txt firstrun.sh user-data network-config meta-data rpi-preseed.toml; do
   [ ! -e "$boot/$f" ] || custom="$custom $f"
done
[ -z "$custom" ] && ok "no first-boot customisation files on the boot partition" || bad "boot partition holds$custom"

# Wi-Fi: no network configuration with a key.
wifi=$(find "$root/etc/wpa_supplicant" "$root/etc/NetworkManager/system-connections" "$root/var/lib/iwd" \
   "$boot" -type f \( -name '*.conf' -o -name '*.nmconnection' -o -name '*.psk' \) 2> /dev/null || true)
for f in $wifi; do
   case $f in */wpa_supplicant/ifupdown.sh | */wpa_supplicant/action_wpa.sh | "$boot"/config.txt) continue ;; esac
   if grep -qIE '^[[:space:]]*(psk|wpa-psk|sae_password|password|Passphrase|PreSharedKey)[[:space:]]*=' "$f"; then
      bad "Wi-Fi key in $f"
   fi
done
psk=$(grep -rlIsE '^[[:space:]]*psk=' "$root/etc" "$boot" || true)
[ -z "$psk" ] && ok "no psk= line in /etc or on the boot partition" || bad "psk= in: $psk"
[ ! -e "$root/etc/wpa_supplicant/wpa_supplicant.conf" ] && ok "no wpa_supplicant.conf" ||
   bad "/etc/wpa_supplicant/wpa_supplicant.conf exists"

echo "== authorized_keys (filled in at flash time)"
find "$root/home" "$root/root" -name authorized_keys -exec sh -c 'echo "$1: $(grep -c . "$1" || true) keys"' _ {} \; 2> /dev/null || true

exit $fail
