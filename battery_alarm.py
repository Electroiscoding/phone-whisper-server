import json
import math
import os
import struct
import subprocess
import sys
import time
import wave

HOME = "/data/data/com.termux/files/home"
BIN = "/data/data/com.termux/files/usr/bin"
SHERPA_BIN = f"{HOME}/sherpa-tts/sherpa-onnx-offline-tts"
SHERPA_DIR = f"{HOME}/sherpa-tts"
TELEMETRY_PATH = "/data/local/tmp/battery_telemetry.json"
BATTERY_WAV = os.path.join(HOME, "horrendous_alarm.wav")
WAKEUP_WAV = os.path.join(HOME, "wakeup_0830.wav")

THRESHOLD = 20
INTERVAL_SEC = 600
POLL_SEC = 15
ACTIVE_START_HOUR = 8   # 08:00 local time
ACTIVE_END_HOUR = 22    # 22:00 local time (quiet 22:00 - 08:00)
WAKEUP_HOUR = 8
WAKEUP_MINUTE = 30
WAKEUP_VOLUMES = ["60%", "85%", "100%"]
SR = 22050


def is_active_hours():
    hour = time.localtime().tm_hour
    return ACTIVE_START_HOUR <= hour < ACTIVE_END_HOUR


def write_wav(path, samples, sr=SR):
    buf = bytearray()
    for s in samples:
        v = max(-1.0, min(1.0, s))
        buf += struct.pack("<h", int(v * 32767))
    with wave.open(path, "w") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(buf))


def read_wav_mono(path):
    with wave.open(path, "r") as w:
        sr = w.getframerate()
        n = w.getnframes()
        raw = w.readframes(n)
    vals = [x[0] / 32768.0 for x in struct.iter_unpack("<h", raw)]
    if sr == SR:
        return vals
    ratio = sr / SR
    out_len = int(len(vals) / ratio)
    return [vals[min(len(vals) - 1, int(i * ratio))] for i in range(out_len)]


def generate_alarm_wav(path=BATTERY_WAV, dur=6.0):
    samples = []
    total = int(SR * dur)
    for i in range(total):
        t = i / SR
        gate = 1.0 if int(t * 6) % 2 == 0 else 0.35
        sweep = 900.0 + 1700.0 * abs(math.sin(2.0 * math.pi * 2.5 * t))
        s1 = 1.0 if math.sin(2.0 * math.pi * sweep * t) >= 0 else -1.0
        s2 = 1.0 if math.sin(2.0 * math.pi * (sweep * 1.4142) * t) >= 0 else -1.0
        s3 = math.sin(2.0 * math.pi * (3100.0 + 400.0 * math.sin(2.0 * math.pi * 19.0 * t)) * t)
        samples.append((0.45 * s1 + 0.35 * s2 + 0.35 * s3) * gate)
    write_wav(path, samples)


def synth_tts(text, voice="amy", speed=1.0, out_path="/tmp/tts_tmp.wav"):
    vdir = os.path.join(SHERPA_DIR, f"vits-piper-en_US-{voice}-low")
    model = os.path.join(vdir, f"en_US-{voice}-low.onnx")
    tokens = os.path.join(vdir, "tokens.txt")
    data_dir = os.path.join(vdir, "espeak-ng-data")
    length_scale = 1.0 / max(0.5, min(2.0, speed))
    cmd = [
        SHERPA_BIN,
        "--num-threads=4",
        f"--vits-model={model}",
        f"--vits-tokens={tokens}",
        f"--vits-data-dir={data_dir}",
        f"--vits-length-scale={length_scale:.2f}",
        f"--output-filename={out_path}",
        text,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return read_wav_mono(out_path)


def nerve_buzzer(dur=4.5, base_freq=2750.0):
    n = int(SR * dur)
    out = []
    pattern = [(0.11, True), (0.06, False), (0.11, True), (0.06, False), (0.22, True), (0.14, False), (0.09, True), (0.05, False)]
    cycle = sum(d for d, _ in pattern)
    for i in range(n):
        t = i / SR
        pos = t % cycle
        acc = 0.0
        on = False
        for d, flag in pattern:
            acc += d
            if pos < acc:
                on = flag
                break
        if not on:
            out.append(0.0)
            continue
        mod = 0.65 + 0.35 * (1.0 if math.sin(2.0 * math.pi * 28.0 * t) >= 0 else -0.3)
        f1 = base_freq + 450.0 * (1.0 if int(t * 9) % 2 == 0 else 0.0)
        s1 = 1.0 if math.sin(2.0 * math.pi * f1 * t) >= 0 else -1.0
        s2 = math.sin(2.0 * math.pi * (f1 * 1.4142) * t)
        out.append(mod * (0.6 * s1 + 0.4 * s2))
    return out


def generate_wakeup_wav(path=WAKEUP_WAV):
    speeches = [
        ("lessac", 1.05, "Wake up. It is eight thirty A M. Time to get out of bed."),
        ("amy", 1.05, "Do not hit snooze. Stand up and start your day right now."),
        ("lessac", 1.08, "Get up now. Drink some water and wash your face."),
        ("amy", 1.10, "Final reminder. Out of bed immediately!"),
    ]
    pause = [0.0] * int(SR * 0.25)
    track = []
    track.extend(nerve_buzzer(4.5, 2650.0))
    for idx, (voice, spd, text) in enumerate(speeches):
        tmp_wav = os.path.join(HOME, f".tts_part_{idx}.wav")
        if os.path.exists(SHERPA_BIN):
            tts_samples = synth_tts(text, voice=voice, speed=spd, out_path=tmp_wav)
            track.extend([max(-1.0, min(1.0, s * 1.35)) for s in tts_samples])
            try:
                os.remove(tmp_wav)
            except OSError:
                pass
        track.extend(pause)
        track.extend(nerve_buzzer(4.2 if idx < len(speeches) - 1 else 5.5, 2800.0 + idx * 120.0))
        track.extend(pause)
    write_wav(path, track)


def ensure_audio(volume="100%"):
    env = os.environ.copy()
    env["PATH"] = f"{BIN}:{env.get('PATH', '')}"
    env["HOME"] = HOME
    if subprocess.run([f"{BIN}/pulseaudio", "--check"], env=env, stderr=subprocess.DEVNULL).returncode != 0:
        subprocess.run([f"{BIN}/pulseaudio", "--start", "--exit-idle-time=-1"], env=env)
        time.sleep(1)
    subprocess.run([f"{BIN}/pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"], env=env, stderr=subprocess.DEVNULL)
    subprocess.run([f"{BIN}/pactl", "set-sink-volume", "@DEFAULT_SINK@", volume], env=env, stderr=subprocess.DEVNULL)
    return env


def play_wav(path, volume="100%"):
    env = ensure_audio(volume=volume)
    subprocess.run([f"{BIN}/paplay", path], env=env, check=True)


def read_battery():
    with open(TELEMETRY_PATH, "r") as f:
        return json.load(f)


def main():
    if not os.path.exists(BATTERY_WAV):
        generate_alarm_wav()
    if "--rebuild" in sys.argv or not os.path.exists(WAKEUP_WAV):
        print("Synthesizing generic 08:30 wake-up track...", flush=True)
        generate_wakeup_wav()

    if "--test" in sys.argv:
        print("Playing battery test alarm...", flush=True)
        play_wav(BATTERY_WAV, volume="85%")
        print("Battery test alarm finished.", flush=True)
        return

    if "--test-wakeup" in sys.argv:
        print("Playing 08:30 wake-up track (75%)...", flush=True)
        play_wav(WAKEUP_WAV, volume="75%")
        print("Wake-up test finished.", flush=True)
        return

    print(
        f"Alarm daemon started (battery<={THRESHOLD}% every {INTERVAL_SEC}s [{ACTIVE_START_HOUR:02d}:00-{ACTIVE_END_HOUR:02d}:00], daily wakeup {WAKEUP_HOUR:02d}:{WAKEUP_MINUTE:02d} ramp={WAKEUP_VOLUMES})",
        flush=True,
    )
    last_battery_alarm = 0.0
    last_wakeup_date = None

    while True:
        try:
            lt = time.localtime()
            today = time.strftime("%Y-%m-%d", lt)

            if lt.tm_hour == WAKEUP_HOUR and lt.tm_min == WAKEUP_MINUTE and last_wakeup_date != today:
                last_wakeup_date = today
                print(f"[{today} {lt.tm_hour:02d}:{lt.tm_min:02d}] WAKEUP ALARM TRIGGERED!", flush=True)
                for idx, vol in enumerate(WAKEUP_VOLUMES):
                    play_wav(WAKEUP_WAV, volume=vol)
                    if idx < len(WAKEUP_VOLUMES) - 1:
                        time.sleep(6)

            data = read_battery()
            lvl = int(data.get("level", 100))
            status = data.get("status", "")
            if lvl <= THRESHOLD and status != "Charging" and is_active_hours():
                now = time.time()
                if now - last_battery_alarm >= INTERVAL_SEC:
                    ts = time.strftime("%Y-%m-%d %H:%M:%S", lt)
                    print(f"[{ts}] BATTERY ALERT level={lvl}% status={status}", flush=True)
                    play_wav(BATTERY_WAV, volume="85%")
                    last_battery_alarm = time.time()
            elif lvl > THRESHOLD or status == "Charging" or not is_active_hours():
                last_battery_alarm = 0.0
        except Exception as e:
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{ts}] Error: {e}", flush=True)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
