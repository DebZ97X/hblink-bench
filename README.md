# HBlink4 bench sender

Send one or two synthetic DMR group calls through a single Homebrew peer. Each slot has its own caller ID, talkgroup, text, and stream ID. The generated phrase repeats within one continuous call on each active slot.

## What you can test

- **Receiver behavior.** Check late entry, switching between active timeslots, and whether caller information and audio follow the selected slot.
- **Peer connectivity.** Confirm that HBlink4 accepts the peer connection and receives DMR voice traffic from it.
- **Talkgroup routing.** Verify at the receiving peer, hotspot, or radio that traffic arrives on the expected talkgroup and timeslot.
- **Sustained traffic.** Run a longer call on one or both slots and watch for interruptions at the receiving end.

## Use case: Turn a WPSD duplex hotspot into a local DMR test transmitter

Traffic path: `hblink-bench-tx → HBlink4 → WPSD duplex hotspot → radio`

The bench sender connects to HBlink4 as a Homebrew peer. HBlink4 routes
the test calls to the WPSD duplex hotspot, which transmits them over RF.
Use distinct caller IDs, talkgroups, and spoken phrases on TS1 and TS2
so you can verify which caller and audio the radio receives.

To test late entry, start the test call before the radio begins listening
to the target channel. Switch to that channel mid-call, or power on with
it already selected to test cold acquisition. Run the test twice on
the same radio channel. First, transmit only on that channel's timeslot.
Then repeat with both timeslots transmitting.

## Setup on Linux

Install Python 3.11 or later with `venv`, eSpeak NG, SoX, Make, and C/C++ compilers. On Debian:

```bash
sudo apt install python3-venv espeak-ng sox build-essential
```

The package includes the OpenDMR 1.0.0 source at commit `d28164b` with the two encoder packing fixes used for bench testing. Build it from the project directory using the command below. The example TOML points to the resulting executable. To use another tested build, change `[voice].codec` to its path or a command on `PATH`.

Configure a dedicated peer on your HBlink4 server and allow the talkgroup you intend to send on each slot. The sender connects over IPv4 and generates color-code-1 bursts.

```bash
make -C vendor/OpenDMR -j2
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
(umask 077; cp -n bench.example.toml bench.toml)
nano bench.toml
```

In `bench.toml`, replace the example host, port, peer ID, caller IDs, and talkgroups with your own values. Use the talkgroup numbers **as HBlink4 sees them** if your gateway rewrites them. Each slot's `label` appears in the terminal, and `text` controls what the generated voice says. The receiver uses the transmitted numeric `caller_id` for its contact lookup.

The program prompts for the peer passphrase unless you set `passphrase` under `[hblink]`. If you store it in `bench.toml`, keep the file private with `chmod 600 bench.toml` and keep it out of Git.

## Run

Start with a short TS1 call and confirm the phrase is intelligible on your radio:

```bash
.venv/bin/python bench.py --slot 1 --duration 5
```

Run with the defaults from `bench.toml`, or override the slot and duration for one run:

```bash
.venv/bin/python bench.py
.venv/bin/python bench.py --slot 2 --duration 30
```

Use `--slot 1` or `--slot 2` for a single slot, and `--slot 3` or `--slot both` for both. `--duration` sets the test duration in seconds. In a dual-slot test, TS1 starts about two seconds before TS2, and both stop together. Command-line overrides leave `bench.toml` unchanged.

The initial transmission starts automatically after login. The program disconnects and exits when the test finishes. The terminal shows the time remaining until the test ends. Run a new command for each test. Press Ctrl+C to end a test early.

## Generated audio

The program generates speech automatically before connecting. It keeps one AMBE clip per slot in `generated/` beside `bench.toml`. Changing a slot's text, the encoder executable, or `[voice].gain_db` regenerates the affected clips. The default input gain is −15 dB. Temporary WAV and PCM files are removed, and an existing AMBE clip is replaced only after the new encode produces complete frames.

Restart the program after editing `bench.toml`. To troubleshoot speech generation or encoding without connecting to HBlink4 or transmitting, run:

```bash
.venv/bin/python bench.py --prepare-only
```

## Bundled codec

OpenDMR runs as a separate executable. Its source, GPLv2 license, and upstream credits are in `vendor/OpenDMR/`. The applied patch and upstream revision are recorded beside that directory.

## License

The bench sender (`bench.py`) is licensed under GPL-3.0-or-later. See `LICENSE`.

Bundled OpenDMR and its encoder patch are distributed under OpenDMR’s GPLv2
terms. See `vendor/OpenDMR/LICENSE` and `vendor/README.md` for the upstream
license, revision, and patch details.
