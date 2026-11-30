#!/bin/sh
# Sourced by dracut in the cmdline hook, so it must not exit. Caps every cpufreq policy to the
# highest available frequency at or below 2.208 GHz. Does nothing when there are no policies.
a14cc_cap=2208000
for a14cc_p in /sys/devices/system/cpu/cpufreq/policy*; do
  [ -r "$a14cc_p/scaling_available_frequencies" ] || continue
  a14cc_best=0
  for a14cc_f in $(cat "$a14cc_p/scaling_available_frequencies"); do
    [ "$a14cc_f" -le $a14cc_cap ] && [ "$a14cc_f" -gt $a14cc_best ] && a14cc_best=$a14cc_f
  done
  [ $a14cc_best -gt 0 ] && echo $a14cc_best > "$a14cc_p/scaling_max_freq" 2>/dev/null
  echo "a14-cpu-cap-early: ${a14cc_p##*/} max=$(cat "$a14cc_p/scaling_max_freq")" > /dev/kmsg 2>/dev/null
done
unset a14cc_cap a14cc_p a14cc_best a14cc_f
