#!/usr/bin/env python3
"""The parts of the checks that run on the laptop, in the test image, as root.

image-test.py on the Pi copies this file to the laptop at each boot and runs it over SSH:

    checks.py COMMAND [ARGUMENT]...

Each command prints one JSON object. The commands that judge something themselves (audio, cameras)
print {"result", "reason", "numbers"}; the others print what they read.
"""

import array
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

IMAGE = Path("/usr/lib/a14/image.json")
UPDATES = Path("/lib/firmware/updates")
RUN = Path("/run/a14")
MODEL = "UX3407NA"
DSP_FIRMWARE = "qcom/glymur/ASUSTeK/UX3407NA/qcadsp8480.mbn"    # for the sound and the battery
BATTERY = Path("/sys/class/power_supply/qcom-battmgr-bat")
CHARGE_WAIT = 10

RATE = 48000
TONE_HZ = 1000
TONE_AMPLITUDE = 0.25       # of full scale; the driver's ceiling on the gain still applies
TONE_SECONDS = 4
LISTEN_SECONDS = 2
MARGIN_DB = 20
PLAYBACK, CAPTURE = 0, 1    # MultiMedia1 to the speakers, MultiMedia2 from the microphones

# Each camera's sensor, the path a frame takes through the camera subsystem to its video device,
# the V4L2 pixel format of the 10-bit packed frame and the frame size.
CAMERAS = {
    "RGB": {"sensor": "ov02c10", "path": ["msm_csiphy4", "msm_csid1", "msm_vfe1_rdi0"],
            "video": "msm_vfe1_video0", "code": "SGRBG10_1X10", "pixels": "pgAA",
            "size": (1928, 1092)},
    "IR": {"sensor": "hm1092", "path": ["msm_csiphy0", "msm_csid0", "msm_vfe0_rdi0"],
           "video": "msm_vfe0_video0", "code": "Y10_1X10", "pixels": "Y10P",
           "size": (560, 360)},
}
SKIP_FRAMES = 15            # until the exposure has settled
# In 8-bit steps: frames taken with the lid closed have a variance of 0.2 to 2 and a mean of 8 to 18.
VARIANCE_FLOOR = 8
DARK_MEAN = 25
# The IR sensor sees little indoors, because its emitter is off. From the lowest to the highest
# exposure and gain the mean or the variance of its frame rises by at least this much. Measured
# in a lit room: mean 8 to 244. With the gain alone, as in the dark: variance 0.2 to 30.
IR_RISE = 8
IR_CONTROLS = ("exposure", "analogue_gain")


class Problem(Exception):
    """A check cannot go on; the message is the reason."""


def call(*argv, timeout=60, check=True):
    result = subprocess.run([str(a) for a in argv], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, timeout=timeout)
    if check and result.returncode != 0:
        tail = " | ".join(result.stdout.strip().splitlines()[-3:])
        raise Problem(f"{argv[0]} failed (exit {result.returncode}): {tail}")
    return result.stdout


def read(path, default=""):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return default


def result(outcome, reason="", **numbers):
    return {"result": outcome, "reason": reason, "numbers": numbers}


def missing(what, firmware):
    """The result for a device that is not there: a skip off the A14 or without the firmware it
    needs, else a fault of the kernel."""
    if MODEL not in read("/sys/class/dmi/id/product_name"):
        return result("skip", f"no {what} on this machine")
    if firmware and not (UPDATES / firmware).exists():
        return result("skip", f"no {what}: the image has no {firmware} (ASUS firmware)")
    return result("fail", f"no {what}")


# boot

def facts(_):
    """What the Pi records about the image and the machine."""
    present = read("/sys/devices/system/cpu/present")
    failed = [line.split()[0] for line in call(
        "systemctl", "list-units", "--failed", "--plain", "--no-legend").splitlines() if line]
    return {"image": json.loads(IMAGE.read_text()), "release": os.uname().release,
            "bios": read("/sys/class/dmi/id/bios_version"),
            "model": read("/sys/class/dmi/id/product_name"),
            "failed": failed, "present": present,
            "online": read("/sys/devices/system/cpu/online"), "cpus": os.cpu_count()}


# audio

def card_number(cards):
    """The number of the A14's sound card in /proc/asound/cards, or None."""
    found = re.search(r"^\s*(\d+)\s+\[.*GLYMUR", cards, re.M | re.I)
    return int(found.group(1)) if found else None


def tone(channel, seconds=TONE_SECONDS):
    """Stereo 16-bit samples with the tone on one channel (0 left, 1 right)."""
    samples = array.array("h", bytes(4 * RATE * seconds))
    for n in range(RATE * seconds):
        samples[2 * n + channel] = round(
            TONE_AMPLITUDE * 32767 * math.sin(2 * math.pi * TONE_HZ * n / RATE))
    return samples


def tone_level(samples, rate=RATE, frequency=TONE_HZ):
    """The level of one frequency in 32-bit samples, in dB of full scale."""
    step = 2 * math.pi * frequency / rate
    real = sum(s * math.cos(step * n) for n, s in enumerate(samples))
    imaginary = sum(s * math.sin(step * n) for n, s in enumerate(samples))
    amplitude = 2 * math.hypot(real, imaginary) / len(samples) / 2 ** 31
    return 20 * math.log10(max(amplitude, 1e-10))


def record(card, path):
    call("arecord", "-q", "-D", f"plughw:{card},{CAPTURE}", "-f", "S32_LE", "-r", RATE, "-c", 2,
         "-d", LISTEN_SECONDS, "-t", "raw", path)
    samples = array.array("i", Path(path).read_bytes())
    return [round(tone_level(samples[channel::2]), 1) for channel in (0, 1)]


def judge_audio(quiet, loud):
    """quiet: the level per microphone with no tone; loud: the same per speaker."""
    gains = {speaker: round(max(on - off for on, off in zip(levels, quiet)), 1)
             for speaker, levels in loud.items()}
    low = [f"the {s} speaker is {g} dB above silence" for s, g in gains.items() if g < MARGIN_DB]
    return result("fail" if low else "pass",
                  "; ".join(low) + (f", not {MARGIN_DB}" if low else ""),
                  quiet_db=quiet, **{f"{s}_db": levels for s, levels in loud.items()})


def audio(_):
    card = card_number(read("/proc/asound/cards"))
    if card is None:
        return missing("sound card", DSP_FIRMWARE)
    for device, letter in ((PLAYBACK, "p"), (CAPTURE, "c")):
        if not Path(f"/dev/snd/pcmC{card}D{device}{letter}").exists():
            return result("fail", f"no PCM device pcmC{card}D{device}{letter}")
    call("alsaucm", "-c", f"hw:{card}", "set", "_verb", "HiFi", "set", "_enadev", "Speaker",
         "set", "_enadev", "Mic")
    with tempfile.TemporaryDirectory() as folder:
        recording = Path(folder) / "recording"
        record(card, recording)     # the microphones settle
        quiet, loud = record(card, recording), {}
        for channel, speaker in enumerate(("left", "right")):
            path = Path(folder) / "tone.wav"
            with wave.open(str(path), "wb") as out:
                out.setnchannels(2)
                out.setsampwidth(2)
                out.setframerate(RATE)
                out.writeframes(tone(channel).tobytes())
            player = subprocess.Popen(["aplay", "-q", "-D", f"plughw:{card},{PLAYBACK}", path],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            time.sleep(1)
            loud[speaker] = record(card, recording)
            _, errors = player.communicate(timeout=30)
            if player.returncode != 0:
                return result("fail", f"aplay failed: {errors.strip()}")
    return judge_audio(quiet, loud)


# cameras

def sensor_entity(topology, sensor):
    """The media entity of a sensor ("ov02c10 23-0036") in `media-ctl -p` output, or None."""
    found = re.search(rf"^- entity \d+: ({re.escape(sensor)} [0-9a-f]+-[0-9a-f]+) \(", topology,
                      re.M)
    return found.group(1) if found else None


def pipeline(camera, entity):
    """media-ctl's arguments: the links and the format of every pad on the way."""
    path, (width, height) = camera["path"], camera["size"]
    form = f"[fmt:{camera['code']}/{width}x{height} field:none]"
    links = [f'"{a}":1->"{b}":0[1]' for a, b in zip(path, path[1:])]
    formats = [f'"{entity}":0{form}'] + [f'"{name}":0{form}' for name in path]
    return ["--links", ",".join(links)], ["--set-v4l2", ",".join(formats)]


def frame_numbers(data, stride, size):
    """(mean, variance) of a 10-bit packed frame, in 8-bit steps, from a sample of its pixels.
    Four pixels are five bytes; the first four hold the upper 8 bits of each."""
    width, height = size
    if len(data) != stride * height or stride < width * 5 // 4:
        raise Problem(f"the frame has {len(data)} bytes with {stride} a line, not {height} "
                      f"lines of {width} pixels")
    picked = [data[row * stride + column] for row in range(0, height, 4)
              for column in range(0, width * 5 // 4, 35)]
    mean = sum(picked) / len(picked)
    return mean, sum((p - mean) ** 2 for p in picked) / len(picked)


def control_limits(listing, names):
    """{control: {"min", "max", "value"}} from `v4l2-ctl --list-ctrls`."""
    limits = {}
    for name in names:
        found = re.search(rf"^\s*{name} 0x.*$", listing, re.M)
        values = dict(re.findall(r"\b(min|max|value)=(-?\d+)", found.group(0) if found else ""))
        if len(values) != 3:
            raise Problem(f"the sensor has no control {name}")
        limits[name] = {key: int(value) for key, value in values.items()}
    return limits


def judge_cameras(frames):
    """frames: {name: (mean, variance)} of RGB, IR (as the sensor starts), IR_low and IR_high."""
    numbers = {f"{name}_{key}": round(value, 1) for name, frame in frames.items()
               for key, value in zip(("mean", "variance"), frame)}
    if all(high - low < IR_RISE for low, high in zip(frames["IR_low"], frames["IR_high"])):
        return result("fail", "the frame of the IR camera does not change from the lowest to the "
                      "highest exposure and gain", **numbers)
    rgb, ir = frames["RGB"], frames["IR"]
    if rgb[1] < VARIANCE_FLOOR:
        if all(mean < DARK_MEAN and variance < VARIANCE_FLOOR for mean, variance in (rgb, ir)):
            return result("skip", "both frames are dark: is the lid closed or the room dark?",
                          **numbers)
        return result("fail", "the frame of the RGB camera is flat", **numbers)
    return result("pass", **numbers)


def capture(media, camera, entity):
    links, formats = pipeline(camera, entity)
    call("media-ctl", "-d", media, "--reset")
    call("media-ctl", "-d", media, *links)
    call("media-ctl", "-d", media, *formats)
    video = call("media-ctl", "-d", media, "--entity", camera["video"]).strip()
    width, height = camera["size"]
    call("v4l2-ctl", "-d", video,
         f"--set-fmt-video=width={width},height={height},pixelformat={camera['pixels']}")
    stride = re.search(r"Bytes per Line\s*:\s*(\d+)",
                       call("v4l2-ctl", "-d", video, "--get-fmt-video"))
    if not stride:
        raise Problem(f"{video} gives no line length")
    with tempfile.TemporaryDirectory() as folder:
        frame = Path(folder) / "frame"
        call("timeout", 30, "v4l2-ctl", "-d", video, "--stream-mmap", "--stream-count=1",
             f"--stream-skip={SKIP_FRAMES}", f"--stream-to={frame}")
        return frame_numbers(frame.read_bytes(), int(stride.group(1)), camera["size"])


def set_controls(device, limits, key):
    call("v4l2-ctl", "-d", device, "--set-ctrl",
         ",".join(f"{name}={limit[key]}" for name, limit in limits.items()))


def ir_range(media, camera, entity):
    """The IR frame at the lowest and the highest exposure and gain, which are then set back."""
    device = call("media-ctl", "-d", media, "--entity", entity).strip()
    limits = control_limits(call("v4l2-ctl", "-d", device, "--list-ctrls"), IR_CONTROLS)
    frames = {}
    try:
        for name, key in (("IR_low", "min"), ("IR_high", "max")):
            set_controls(device, limits, key)
            frames[name] = capture(media, camera, entity)
    finally:
        set_controls(device, limits, "value")
    return frames


def cameras(_):
    for media in sorted(Path("/dev").glob("media*")):
        topology = call("media-ctl", "-d", media, "-p")
        if "msm_csid0" in topology:
            break
    else:
        return missing("camera subsystem", None)
    frames = {}
    for name, camera in CAMERAS.items():
        entity = sensor_entity(topology, camera["sensor"])
        if entity is None:
            return missing(f"{name} camera ({camera['sensor']})", None)
        try:
            frames[name] = capture(media, camera, entity)
            if name == "IR":
                frames.update(ir_range(media, camera, entity))
        except Problem as problem:
            return result("fail", f"{name} camera: {problem}")
    return judge_cameras(frames)


# Wi-Fi

def interface():
    found = sorted(p.parent.name for p in Path("/sys/class/net").glob("*/phy80211"))
    return found[0] if found else None


def wifi_scan(_):
    """The networks a scan finds: how many, not which."""
    wlan = interface()
    if wlan is None:
        return missing("Wi-Fi device", "ath12k/QCC2072/hw1.0/board-2.bin")
    call("ip", "link", "set", wlan, "up")
    count = 0
    for _ in range(3):      # the first scan after a start can find nothing or be busy
        output = call("iw", "dev", wlan, "scan", check=False)
        count = len(re.findall(r"^BSS ", output, re.M))
        if count:
            return result("pass", networks=count)
        time.sleep(3)
    return result("fail", "the scan finds no network", networks=0)


def wifi_address(wlan):
    found = re.search(r"\binet ([0-9.]+)/", call("ip", "-4", "addr", "show", "dev", wlan))
    return found.group(1) if found else None


def wifi_join(args):
    """Join the network of the wpa_supplicant configuration on standard input. With the argument
    reset the interface is set down and up first."""
    wlan = interface()
    config = RUN / "wpa.conf"
    fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(sys.stdin.read())
    call("systemctl", "stop", "a14-wpa.service", check=False)
    if args == ["reset"]:
        call("ip", "link", "set", wlan, "down")
        time.sleep(2)
        call("ip", "link", "set", wlan, "up")
    call("systemd-run", "--unit=a14-wpa", "--collect", "wpa_supplicant", "-i", wlan, "-c", config)
    end = time.monotonic() + 60
    while time.monotonic() < end:
        if associated(wlan) and wifi_address(wlan):
            return {"joined": True, "address": wifi_address(wlan)}
        time.sleep(1)
    return {"joined": False, "associated": associated(wlan)}


def wifi_send(args):
    """Send to HOST PORT over Wi-Fi for SECONDS; the Pi counts what arrives."""
    host, port, seconds = args[0], int(args[1]), float(args[2])
    sent, block = 0, bytes(65536)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as link:
        link.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface().encode())
        link.settimeout(15)
        link.connect((host, port))
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            sent += link.send(block)
    return {"sent": sent}


def associated(wlan):
    return "Connected to" in call("iw", "dev", wlan, "link", check=False)


def wake_ready(_):
    """What a full suspend needs to be woken over Wi-Fi."""
    wlan = interface()
    if wlan is None:
        return {"associated": False, "magic_packet": False, "mac": None,
                "address": None}
    phy = read(f"/sys/class/net/{wlan}/phy80211/name")
    return {"associated": associated(wlan), "mac": read(f"/sys/class/net/{wlan}/address"),
            "address": wifi_address(wlan), "magic_packet": "magic packet" in call("iw", "phy", phy, "wowlan", "show",
                                                   check=False)}


# clock

def clock_set(args):
    """Set the system and the hardware clock to SECONDS since 1970, then read the hardware one."""
    time.clock_settime(time.CLOCK_REALTIME, float(args[0]))
    call("hwclock", "--systohc", "--utc")
    return {"rtc": int(read("/sys/class/rtc/rtc0/since_epoch")), "system": time.time()}


def clock_read(_):
    return {"system": time.time()}


# charge limit

def charge_set(args):
    """Set the charge limit to START and END percent. The battery device needs ASUS's firmware
    and can appear some seconds after the start."""
    end = time.monotonic() + (CHARGE_WAIT if (UPDATES / DSP_FIRMWARE).exists() else 0)
    while not (BATTERY / "charge_control_end_threshold").exists():
        if time.monotonic() >= end:
            return {"set": False, "why": "no battery device with a charge limit"}
        time.sleep(1)
    files = [BATTERY / f"charge_control_{name}_threshold" for name in ("start", "end")]
    for path, value in zip(files, args):
        path.write_text(value)
    return {"set": True, "start": int(read(files[0])), "end": int(read(files[1]))}


# suspend

def successes():
    return int(read("/sys/power/suspend_stats/success", "0"))


def suspend(args):
    """Suspend COUNT times with pm_test MODE. Runs as a unit of its own, because SSH does not
    last through a suspend; the result goes to /run/a14/suspend.json."""
    mode, count = args[0], int(args[1])
    out = {"before": successes(), "returned": 0}
    time.sleep(2)           # the SSH connection that started this ends
    for _ in range(count):
        call("/usr/local/sbin/a14-heartbeat", "pause")
        try:
            Path("/sys/power/pm_test").write_text(mode)
            Path("/sys/power/state").write_text("freeze")
            out["returned"] += 1
        except OSError as error:
            out["error"] = f"{error.strerror}; last failed device " + (
                read("/sys/power/suspend_stats/last_failed_dev") or "unknown")
        finally:
            Path("/sys/power/pm_test").write_text("none")
            call("/usr/local/sbin/a14-heartbeat", "resume")
        if "error" in out:
            break
        time.sleep(5)       # the devices come back
    out["after"] = successes()
    new = RUN / "suspend.json.new"
    new.write_text(json.dumps(out))
    new.rename(RUN / "suspend.json")
    return out


COMMANDS = {"facts": facts, "audio": audio, "cameras": cameras, "wifi-scan": wifi_scan,
            "wifi-join": wifi_join, "wifi-send": wifi_send, "wake-ready": wake_ready,
            "charge-set": charge_set, "clock-set": clock_set, "clock-read": clock_read,
            "suspend": suspend}


def main(argv):
    try:
        print(json.dumps(COMMANDS[argv[0]](argv[1:])))
    except (Problem, OSError, subprocess.TimeoutExpired) as problem:
        print(json.dumps(result("fail", str(problem))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
