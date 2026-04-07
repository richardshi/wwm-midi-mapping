# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

A single-file Python bridge that reads live MIDI input and emits virtual keyboard events for the game *Where Winds Meet* running under Linux/Proton. It maps MIDI notes to the game's 21-key or 36-key qwerty layout via Linux `uinput`.

## Running

```bash
# List available MIDI ports
python wwm_midi_bridge.py --list-ports

# Run with a config file
python wwm_midi_bridge.py --config wwm_config.json

# Default config (uses wwm_config.example.json if no --config given)
python wwm_midi_bridge.py
```

Requires Python 3.9+. Dependencies: `python-rtmidi`, `evdev`. Running the bridge requires:
- The `uinput` kernel module loaded: `sudo modprobe uinput`
- Write access to `/dev/uinput` (add user to `uinput` group, or run with `sudo`)

## MIDI port debugging

**Always verify the script opened the correct port on startup** — it prints the port name. A common issue is connecting to `Midi Through` (a virtual loopback) instead of the real hardware interface.

```bash
aconnect -i -l      # list ALSA MIDI clients and ports
aseqdump -l         # alternative listing
aseqdump -p 28:0    # verify a specific port is receiving events
```

The physical device appears under the interface name (e.g. `E-MU XMidi1X1 Tab Out`), not the keyboard brand. Set `midi_port_substring` to a unique part of that name.

## Configuration

Copy `wwm_config.example.json` to `wwm_config.json` and adjust. All fields map directly to `Config` dataclass fields in `wwm_midi_bridge.py`. Key fields:

- `midi_port_substring` / `midi_port_index` — port selection (substring match takes priority)
- `midi_port_substring` / `midi_port_index` — port selection (substring match takes priority)
- `mode` — `"21"` or `"36"` (layout size; accidental mapping is identical in both modes)
- `base_midi_c` — MIDI note number for the lowest C in the game layout (default 48 = C3)
- `base_keys_21` — 21 qwerty keys mapping 3 octaves of natural notes, bottom to top (C D E F G A B × 3 rows)
- Timing fields (`chord_window_ms`, `tap_hold_ms`, etc.) — tune to game responsiveness

## Architecture

Everything lives in `wwm_midi_bridge.py`. The data flow is:

```
MIDI keyboard → rtmidi callback → NoteEvent queue
                                        ↓ (chord_window_ms batching)
                                  ChordMapper.map_batch()
                                        ↓
                                  FastPressEmitter.emit_chord()
                                        ↓
                                  uinput virtual keyboard events → game
```

**Key classes:**

- `Config` / `load_config` — flat dataclass; JSON keys map 1:1 to fields
- `ChordMapper` — maps a batch of `NoteEvent`s to `KeyCombo`s. Handles octave range fitting (`choose_global_shift`), fixed-mapping accidental lookup via `CHROMATIC_DEGREES` (C#→Shift+C, D#→Ctrl+E, F#→Shift+F, G#→Shift+G, A#→Ctrl+B), and conflict resolution (no two notes share a base key)
- `FastPressEmitter` — groups `KeyCombo`s by modifier set; each group is sent as one batched keydown `syn()` → `tap_hold_ms` → one batched keyup `syn()`. Modifier press/release surrounds the base-key batch with configurable `modifier_pre_hold_ms` / `modifier_post_hold_ms` gaps. Mixed natural+accidental chords cannot be truly simultaneous — WWM reads SHIFT/CTRL as global modifier state, so each modifier group must be a separate sequential tap.
- `LiveMidiBridge` — wires everything together; the MIDI callback pushes onto a `deque`; a worker thread drains it after `chord_window_ms` and drives mapper + emitter

**`KeyCombo`** is `(modifiers: tuple[str], key: str)` normalized to lowercase. Each note produces exactly one candidate via `CHROMATIC_DEGREES`; conflict resolution in `map_batch` handles cases where two notes in a chord would land on the same base key.
