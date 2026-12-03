#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Send repeatable, independently controlled DMR voice calls to HBlink4."""
import argparse
from dataclasses import dataclass
from getpass import getpass
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import secrets
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib

from bitarray import bitarray
from dmr_utils3 import bptc
from dmr_utils3.const import BS_DATA_SYNC, BS_VOICE_SYNC, EMB, SLOT_TYPE

INTERVAL = 0.060
PING_INTERVAL = 5
PONG_TIMEOUT = 20


def slot_selection(value):
    choices = {"1": (1,), "2": (2,), "3": (1, 2), "both": (1, 2)}
    try:
        return choices[str(value).lower()]
    except KeyError:
        raise ValueError("slot must be 1, 2, 3, or both") from None


def positive_duration(value):
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ValueError("duration must be a finite number greater than zero")
    return result


def integer(value, name, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer from {low} to {high}")
    return value


@dataclass(frozen=True)
class Slot:
    number: int
    label: str
    caller: int
    group: int
    text: str

    @classmethod
    def load(cls, config, number):
        section = config[f"ts{number}"]
        phrase = section["text"]
        if not isinstance(phrase, str) or not phrase.strip():
            raise ValueError(f"ts{number}.text must contain a phrase")
        return cls(number, section.get("label", f"TS{number}"),
                   integer(section["caller_id"], f"ts{number}.caller_id", 1, 0xffffff),
                   integer(section["talkgroup"], f"ts{number}.talkgroup", 1, 0xffffff), phrase)


def air_order():
    w = [0, 1] * 11 + [0, 2] * 7
    x = [23,10,22,9,21,8,20,7,19,6,18,5,17,4,16,3,15,2,
         14,1,13,0,12,10,11,9,10,8,9,7,8,6,7,5,6,4]
    y = [0, 2] * 4 + [0, 3] * 2 + [1, 3] * 12
    z = [5,3,4,2,3,1,2,0,1,13,0,12,22,11,21,10,20,9,
         19,8,18,7,17,6,16,5,15,4,14,3,13,2,12,1,11,0]
    canonical = {
        (row, column): start + width - 1 - column
        for row, (start, width) in enumerate(((0, 24), (24, 23), (47, 11), (58, 14)))
        for column in range(width)
    }
    return tuple(canonical[position] for group in zip(zip(w, x), zip(y, z))
                 for position in group)


AIR_ORDER = air_order()


def air_frames(data):
    frames = []
    for offset in range(0, len(data), 9):
        frame = bitarray(endian="big")
        frame.frombytes(data[offset:offset + 9])
        frames.append(bitarray((frame[index] for index in AIR_ORDER), endian="big"))
    return frames


def prepare_audio(slot, voice, root):
    gain = float(voice.get("gain_db", -15))
    if not math.isfinite(gain):
        raise ValueError("voice.gain_db must be finite")
    codec = os.path.expanduser(voice.get("codec", "dmr_codec"))
    if "/" in codec:
        codec = str(root / codec)
    codec = shutil.which(codec)
    if not codec:
        raise ValueError("Set voice.codec to the tested dmr_codec executable")
    encoder_hash = sha256(Path(codec).read_bytes()).hexdigest()
    cache_key = [slot.text, gain, encoder_hash]
    directory = root / "generated"
    directory.mkdir(exist_ok=True)
    audio = directory / f"ts{slot.number}.ambe"
    metadata = audio.with_suffix(".json")
    try:
        cached = audio.read_bytes()
        saved = json.loads(metadata.read_text())
        if (cached and len(cached) % 9 == 0
                and saved == [cache_key, sha256(cached).hexdigest()]):
            print(f"TS{slot.number}: using cached audio", flush=True)
            return air_frames(cached)
    except (FileNotFoundError, ValueError):
        pass

    print(f"TS{slot.number}: generating speech at {gain:g} dB input gain", flush=True)
    with tempfile.TemporaryDirectory(prefix=f".ts{slot.number}-", dir=directory) as temporary:
        temp = Path(temporary)
        wav, pcm, ambe = (temp / name for name in ("voice.wav", "voice.pcm", "voice.ambe"))
        subprocess.run(["espeak-ng", "-w", str(wav), "--stdin"], input=slot.text,
                       text=True, check=True)
        subprocess.run(["sox", str(wav), "-t", "raw", "-r", "8000", "-e",
                        "signed-integer", "-b", "16", "-c", "1", "-L", str(pcm),
                        "gain", str(gain), "pad", "0", "0.4"], check=True)
        subprocess.run([codec, "encode", str(pcm), str(ambe)], check=True)
        data = ambe.read_bytes()
        if not data or len(data) % 9:
            raise ValueError(f"TS{slot.number}: encoder did not produce complete AMBE frames")
        stamp = temp / "cache.json"
        stamp.write_text(json.dumps([cache_key, sha256(data).hexdigest()]))
        ambe.replace(audio)
        stamp.replace(metadata)
    return air_frames(data)


class Call:
    def __init__(self, slot, frames, peer, start, duration):
        self.slot = slot
        self.frames = frames
        self.peer = peer
        self.stream = secrets.token_bytes(4)
        self.sequence = 0
        self.voice_bursts = 0
        self.due = start
        self.end = start + 3 * INTERVAL + duration
        self.addresses = slot.caller.to_bytes(3, "big") + slot.group.to_bytes(3, "big")
        lc = b"\0\0\0" + self.addresses[3:] + self.addresses[:3]
        self.header = bptc.encode_header_lc(lc)
        self.terminator = bptc.encode_terminator_lc(lc)
        self.embedded = bptc.encode_emblc(lc)

    def packet(self, flag, payload):
        if len(payload) != 264:
            raise ValueError("DMR burst must be 264 bits")
        slot_flag = flag | (0x80 if self.slot.number == 2 else 0)
        packet = (b"DMRD" + bytes([self.sequence & 255]) + self.addresses
                  + self.peer + bytes([slot_flag]) + self.stream
                  + payload.tobytes() + bytes(2))
        self.sequence += 1
        return packet

    def full_lc(self, ending=False):
        lc = self.terminator if ending else self.header
        slot_type = SLOT_TYPE["VOICE_LC_TERM" if ending else "VOICE_LC_HEAD"]
        return self.packet(0x22 if ending else 0x21,
                           lc[:98] + slot_type[:10] + BS_DATA_SYNC + slot_type[10:] + lc[98:])

    def next_packet(self):
        if self.sequence < 3:
            return self.full_lc()
        phase = self.voice_bursts % 6
        first = self.voice_bursts * 3
        voice = self.frames[first % len(self.frames)].copy()
        for step in (1, 2):
            voice.extend(self.frames[(first + step) % len(self.frames)])
        self.voice_bursts += 1
        if phase == 0:
            middle = BS_VOICE_SYNC
        else:
            emb = EMB[f"BURST_{'ABCDEF'[phase]}"]
            fragment = self.embedded[phase] if phase < 5 else bitarray("0" * 32)
            middle = emb[:8] + fragment + emb[8:]
        return self.packet(phase or 0x10, voice[:108] + middle + voice[108:])


def register(sock, peer, password, slots):
    fields = [
        ("DMBENCH", 8), ("000000000", 9), ("000000000", 9),
        ("00", 2), ("01", 2), ("0.000000", 8), ("0.000000", 9),
        ("000", 3), ("DMR bench", 20), ("HBlink4 test peer", 19),
        (str(sum(slots)), 1), ("", 124), ("hblink-bench", 40), ("hblink-bench", 40),
    ]
    config = b"RPTC" + peer + b"".join(
        value.encode("ascii").ljust(width, b" ") for value, width in fields
    )
    sock.send(b"RPTL" + peer)
    challenge = sock.recv(1024)
    if len(challenge) != 10 or not challenge.startswith(b"RPTACK"):
        raise ValueError(f"Login rejected: {challenge[:6]!r}")
    auth = b"RPTK" + peer + sha256(challenge[6:] + password.encode()).digest()
    for stage, packet in (("Authentication", auth), ("Configuration", config)):
        sock.send(packet)
        reply = sock.recv(1024)
        if reply != b"RPTACK" + peer:
            raise ValueError(f"{stage} rejected: {reply[:6]!r}")


def run_session(sock, peer, slots, frames, initial, duration, stagger):
    active = {}
    show_countdown = sys.stdout.isatty()
    displayed = None

    def clear_countdown():
        nonlocal displayed
        if displayed is not None:
            width = len(f"Time remaining: {displayed}s")
            print("\r" + " " * width + "\r", end="", flush=True)
            displayed = None

    def stop_call(number):
        call = active.pop(number, None)
        if call is None:
            return
        if call.sequence:
            sock.send(call.full_lc(ending=True))
        clear_countdown()
        print(f"TS{number}: stopped after {call.voice_bursts} voice bursts", flush=True)

    ping_at = last_pong = time.monotonic()
    try:
        start = time.monotonic()
        for index, number in enumerate(initial):
            call = Call(slots[number], frames[number], peer, start + index * stagger, duration)
            call.end += (len(initial) - index - 1) * stagger
            active[number] = call
        ends_at = max(call.end for call in active.values())
        print("Connected.", flush=True)
        while active:
            now = time.monotonic()
            for number, call in list(active.items()):
                if now >= call.end:
                    stop_call(number)
                elif now >= call.due:
                    first = call.sequence == 0
                    sock.send(call.next_packet())
                    if first:
                        clear_countdown()
                        print(f"TS{number}: {call.slot.label}, TG{call.slot.group}, "
                              f"caller {call.slot.caller}", flush=True)
                    call.due += INTERVAL
                    if call.due <= now:
                        call.due = now + INTERVAL
            if now - last_pong >= PONG_TIMEOUT:
                raise ValueError("HBlink4 keepalive timed out")
            if now >= ping_at:
                sock.send(b"RPTPING" + peer)
                ping_at = now + PING_INTERVAL
            if not active:
                break

            if show_countdown:
                seconds = max(0, math.ceil(ends_at - time.monotonic()))
                if seconds != displayed:
                    clear_countdown()
                    print(f"Time remaining: {seconds}s", end="", flush=True)
                    displayed = seconds

            deadlines = [ping_at, last_pong + PONG_TIMEOUT]
            deadlines.extend(min(call.due, call.end) for call in active.values())
            ready, _, _ = select.select([sock], [], [], max(0, min(deadlines) - time.monotonic()))
            if sock in ready:
                reply = sock.recv(1024)
                if reply.startswith((b"MSTNAK", b"MSTCL")):
                    raise ValueError(f"HBlink4 ended the session: {reply[:6]!r}")
                if reply.startswith(b"MSTPONG"):
                    last_pong = time.monotonic()
    except KeyboardInterrupt:
        clear_countdown()
        print("\nStopped by operator.", flush=True)
    finally:
        clear_countdown()
        for number in list(active):
            try:
                stop_call(number)
            except OSError:
                pass
        try:
            sock.send(b"RPTCL" + peer)
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("bench.toml"))
    parser.add_argument("--slot", choices=("1", "2", "3", "both"), help="override the TOML slot")
    parser.add_argument("--duration", type=float, help="override call duration in seconds")
    parser.add_argument("--prepare-only", action="store_true", help="build clips without connecting")
    args = parser.parse_args()

    config_path = args.config.expanduser().resolve()
    with config_path.open("rb") as file:
        config = tomllib.load(file)
    test = config.get("test", {})
    initial = slot_selection(args.slot if args.slot is not None else test.get("slot", 3))
    duration = positive_duration(args.duration if args.duration is not None else test.get("duration", 90))
    # TS2 begins on a half-slot offset, as in the two-slot bench run.
    stagger = 2.01
    slots = {number: Slot.load(config, number) for number in initial}
    frames = {
        number: prepare_audio(slot, config.get("voice", {}), config_path.parent)
        for number, slot in slots.items()
    }
    if args.prepare_only:
        return
    hblink = config["hblink"]
    peer_id = integer(hblink["peer_id"], "hblink.peer_id", 1, 0xffffffff)
    port = integer(hblink.get("port", 62031), "hblink.port", 1, 65535)
    peer = peer_id.to_bytes(4, "big")
    password = hblink.get("passphrase") or getpass("Bench peer passphrase: ")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(5)
        sock.connect((hblink["host"], port))
        register(sock, peer, password, initial)
        run_session(sock, peer, slots, frames, initial, duration, stagger)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"hblink-bench: {exc}")
