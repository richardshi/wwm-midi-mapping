# wwm-midi-mapping

A Linux-side bridge that lets your MIDI keyboard play instruments in *Where Winds Meet* by converting MIDI note input into virtual QWERTY keyboard events.

## Approach

Two approaches were considered:

| Approach | Description |
|---|---|
| Hardware | MIDI → Arduino → USB keyboard emulation |
| Software | MIDI → Linux Python script → virtual keyboard |

The software path is feasible and worth trying first.

**Key design decisions:**

- Use a virtual keyboard at the Linux kernel input layer (`uinput`) rather than X11 key injection tools. This is more likely to work with a Steam Windows game running through Proton, since `uinput` events are visible before the display server.
- Use **fast-tap mode** rather than holding keys like a real piano. The game may recognize quick taps more reliably than long held keyboard states.
- Python is fast enough — the real-time work is lightweight (receive MIDI, map notes/chords, emit key events). No need to switch languages unless real testing shows missed notes or unstable timing.

## What `uinput` is and why it is needed

`uinput` is a Linux kernel mechanism that lets a userspace program create a fake/virtual keyboard device. The bridge uses this virtual keyboard to send key presses to the game without going through X11 or Wayland — making it compatible with Proton/Wine.

Load the kernel module if it is not already loaded:

```bash
sudo modprobe uinput
```

You also need write access to `/dev/uinput`. Either run with `sudo`, or add your user to the `uinput` group:

```bash
sudo usermod -aG uinput $USER
# log out and back in, or run: newgrp uinput
```

## Dependencies

```bash
pip install python-rtmidi evdev
```

Python 3.9+ required.

## Running

```bash
# List MIDI ports detected by the script
python wwm_midi_bridge.py --list-ports

# Run with a config file
python wwm_midi_bridge.py --config wwm_config.json
```

Copy `wwm_config.example.json` to `wwm_config.json` and edit before running.

## MIDI port selection and debugging

**The first thing to verify after starting the bridge is that it opened the correct MIDI port.** The script prints the port name it opened on startup.

A common mistake: the script may open `Midi Through:Midi Through Port-0`, which is a virtual loopback — not your physical MIDI interface. This will silently appear to work but receive no real input.

### Finding your real MIDI device

Use these ALSA tools to identify the correct port:

```bash
# List available MIDI ports with client numbers
aconnect -i -l

# Alternative listing
aseqdump -l

# Verify a port is actually receiving events from your keyboard
aseqdump -p <client:port>
# Example: aseqdump -p 28:0
```

The physical interface will appear under the interface's name (e.g. `E-MU XMidi1X1 Tab Out`), not necessarily the keyboard brand. Once you know the name, set `midi_port_substring` in your config to a unique substring of it:

```json
"midi_port_substring": "XMidi"
```

## Configuration

All config fields map directly to the `Config` dataclass. Key fields:

| Field | Description |
|---|---|
| `midi_port_substring` | Substring match for port name (takes priority over index) |
| `midi_port_index` | Fallback port index if substring not set |
| `mode` | `"21"` or `"36"` (layout size; accidental mapping is the same in both) |
| `base_midi_c` | MIDI note number for the lowest C in the layout (default 48 = C3) |
| `base_keys_21` | 21 qwerty keys for natural notes, 3 octaves bottom-to-top |
| `chord_window_ms` | Time window to batch near-simultaneous notes into one chord |
| `tap_hold_ms` | How long each key tap is held |

### Accidental mapping

Accidentals have a fixed mapping defined in `CHROMATIC_DEGREES` — each maps to exactly one modifier + key combination, regardless of `mode`:

| Note | Key sent |
|---|---|
| C# | Shift + C key |
| D# | Ctrl + E key |
| F# | Shift + F key |
| G# | Shift + G key |
| A# | Ctrl + B key |

The C/D/E/F/G/A/B key here refers to the game key assigned to that natural note in the same octave, as configured in `base_keys_21`.

## Architecture

The bridge uses a callback-based MIDI input design:

1. `rtmidi` fires a callback for each incoming MIDI message
2. Note-On events are pushed onto a queue with a timestamp
3. A worker thread batches events that arrive within `chord_window_ms` into a chord
4. `ChordMapper` maps the batch to `KeyCombo`s using `CHROMATIC_DEGREES` (fixed per-note modifier+key lookup), then resolves base-key collisions across the chord
5. `FastPressEmitter` groups combos by modifier set; each group is sent as one batched keydown sync → hold → one batched keyup sync
6. Groups are separated by `group_gap_ms` (default 0); overflow rolling is disabled by default

### Mixed natural/accidental chords

WWM reads SHIFT and CTRL as **global modifier state** — a single chord cannot have some notes natural and others sharp/flat at the same time. Notes that share the same modifier group (e.g. two shifted accidentals) are sent together in one batched sync and register as simultaneous. Notes from different modifier groups (e.g. a natural C and a C#) must be sent sequentially and will land slightly apart. For purely natural chords or purely accidental chords this is invisible; for mixed chords it is a fundamental hardware constraint of keyboard-based input.
