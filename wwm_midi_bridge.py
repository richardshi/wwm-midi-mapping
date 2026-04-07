#!/usr/bin/env python3
"""
Where Winds Meet live MIDI -> virtual keyboard bridge (Linux, Proton-friendly starter)

Design goals:
- Read live MIDI input from a MIDI keyboard using python-rtmidi callbacks
- Batch near-simultaneous note-on events into one chord window
- Map notes into a configurable 21-key / 36-key game layout
- Emit fast key taps via Linux uinput (virtual keyboard), which is the layer most
  likely to be seen by a Windows game running under Proton/Wine
- Handle dense chords by:
    * picking enharmonic candidates (Shift+lower natural vs Ctrl+upper natural)
    * reducing conflicts on the same base key
    * grouping keys by modifier set
    * sending overflow notes as a fast roll if enabled

Important:
- This starter assumes the game behaves best with "fast press" taps, not key holds.
- You should tune the config to your in-game key bindings and timing.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import time
from collections import deque, OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import rtmidi
from evdev import UInput, ecodes as e


# ----------------------------
# Data model
# ----------------------------

@dataclass(frozen=True)
class KeyCombo:
    modifiers: Tuple[str, ...]
    key: str

    def normalized(self) -> "KeyCombo":
        mods = tuple(sorted(m.lower() for m in self.modifiers))
        return KeyCombo(mods, self.key.lower())


@dataclass
class NoteEvent:
    note: int
    velocity: int
    t: float


@dataclass
class Config:
    midi_port_substring: str = ""
    midi_port_index: int = 0

    # Game/key layout
    mode: str = "36"  # "21" or "36"
    base_midi_c: int = 48  # C3 by default
    base_keys_21: List[str] = field(
        default_factory=lambda: [
            "z", "x", "c", "v", "b", "n", "m",
            "a", "s", "d", "f", "g", "h", "j",
            "q", "w", "e", "r", "t", "y", "u",
        ]
    )
    sharp_modifier: str = "shift"
    flat_modifier: str = "ctrl"

    # Timing
    chord_window_ms: float = 30.0
    modifier_pre_hold_ms: float = 2.0
    modifier_post_hold_ms: float = 2.0
    tap_hold_ms: float = 6.0
    group_gap_ms: float = 0.0
    overflow_roll_gap_ms: float = 8.0

    # Chord handling
    # NOTE: mixed natural+accidental chords cannot be truly simultaneous — WWM reads
    # SHIFT/CTRL as global modifier state, so a chord spanning modifier groups must be
    # sent as sequential groups. Keep group_gap_ms=0 and disable overflow roll for
    # chord mode; enable rolling only for single-note melodic lines if needed.
    max_chord_notes: int = 6
    enable_overflow_roll: bool = False
    overflow_roll_limit: int = 3
    preserve_lowest: bool = True
    preserve_highest: bool = True
    prefer_existing_modifier_group: bool = True

    # Range fitting
    candidate_global_octave_shifts: List[int] = field(
        default_factory=lambda: [-24, -12, 0, 12, 24]
    )

    # Debug
    debug: bool = True


def load_config(path: Path) -> Config:
    raw = json.loads(path.read_text())
    cfg = Config()
    for key, value in raw.items():
        if not hasattr(cfg, key):
            raise ValueError(f"Unknown config key: {key}")
        setattr(cfg, key, value)
    if len(cfg.base_keys_21) != 21:
        raise ValueError("base_keys_21 must contain exactly 21 keys.")
    cfg.mode = str(cfg.mode)
    return cfg


# ----------------------------
# Key name parsing
# ----------------------------

NAMED_KEYS: Dict[str, int] = {
    "shift": e.KEY_LEFTSHIFT,
    "ctrl": e.KEY_LEFTCTRL,
    "control": e.KEY_LEFTCTRL,
    "alt": e.KEY_LEFTALT,
    "meta": e.KEY_LEFTMETA,
    "win": e.KEY_LEFTMETA,
    "cmd": e.KEY_LEFTMETA,
    "space": e.KEY_SPACE,
    "spc": e.KEY_SPACE,
    "enter": e.KEY_ENTER,
    "return": e.KEY_ENTER,
    "tab": e.KEY_TAB,
    "esc": e.KEY_ESC,
    "escape": e.KEY_ESC,
    "backspace": e.KEY_BACKSPACE,
    "bs": e.KEY_BACKSPACE,
    "minus": e.KEY_MINUS,
    "-": e.KEY_MINUS,
    "equal": e.KEY_EQUAL,
    "=": e.KEY_EQUAL,
    "leftbrace": e.KEY_LEFTBRACE,
    "[": e.KEY_LEFTBRACE,
    "rightbrace": e.KEY_RIGHTBRACE,
    "]": e.KEY_RIGHTBRACE,
    "semicolon": e.KEY_SEMICOLON,
    ";": e.KEY_SEMICOLON,
    "apostrophe": e.KEY_APOSTROPHE,
    "'": e.KEY_APOSTROPHE,
    "grave": e.KEY_GRAVE,
    "`": e.KEY_GRAVE,
    "backslash": e.KEY_BACKSLASH,
    "\\": e.KEY_BACKSLASH,
    "comma": e.KEY_COMMA,
    ",": e.KEY_COMMA,
    "dot": e.KEY_DOT,
    ".": e.KEY_DOT,
    "slash": e.KEY_SLASH,
    "/": e.KEY_SLASH,
}


def key_name_to_code(name: str) -> int:
    name = name.lower().strip()
    if len(name) == 1 and "a" <= name <= "z":
        return getattr(e, f"KEY_{name.upper()}")
    if len(name) == 1 and "0" <= name <= "9":
        return getattr(e, f"KEY_{name}")
    if name in NAMED_KEYS:
        return NAMED_KEYS[name]
    raise KeyError(f"Unsupported key name: {name}")


# ----------------------------
# Music mapping
# ----------------------------

# (degree_name, modifier_or_None, natural_key_index_within_octave)
# natural_key_index 0-6 maps to C D E F G A B within each octave
CHROMATIC_DEGREES = [
    ("1",  None,    0),  # C
    ("#1", "shift", 0),  # C#  -> Shift + C key
    ("2",  None,    1),  # D
    ("b3", "ctrl",  2),  # D#  -> Ctrl  + E key
    ("3",  None,    2),  # E
    ("4",  None,    3),  # F
    ("#4", "shift", 3),  # F#  -> Shift + F key
    ("5",  None,    4),  # G
    ("#5", "shift", 4),  # G#  -> Shift + G key
    ("6",  None,    5),  # A
    ("b7", "ctrl",  6),  # A#  -> Ctrl  + B key
    ("7",  None,    6),  # B
]


@dataclass
class NoteChoice:
    original_note: int
    fitted_note: int
    velocity: int
    candidates: List[KeyCombo]
    score: float


class ChordMapper:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def choose_global_shift(self, notes: Sequence[int]) -> int:
        if not notes:
            return 0
        low, high = self.window_bounds()
        best_shift = 0
        best_cost = float("inf")
        for shift in self.cfg.candidate_global_octave_shifts:
            cost = 0.0
            for n in notes:
                shifted = n + shift
                # distance to window, modulo octave folding
                while shifted < low:
                    shifted += 12
                    cost += 1
                while shifted > high:
                    shifted -= 12
                    cost += 1
                # gentle penalty for moving too far from original register
                cost += abs(shift) / 24.0
            if cost < best_cost:
                best_cost = cost
                best_shift = shift
        return best_shift

    def window_bounds(self) -> Tuple[int, int]:
        if self.cfg.mode == "21":
            # 3 octaves worth of natural notes, but we still fit chromatically inside C..B
            return self.cfg.base_midi_c, self.cfg.base_midi_c + 35
        if self.cfg.mode == "36":
            return self.cfg.base_midi_c, self.cfg.base_midi_c + 35
        raise ValueError(f"Unsupported mode: {self.cfg.mode}")

    def fit_note(self, note: int) -> int:
        low, high = self.window_bounds()
        while note < low:
            note += 12
        while note > high:
            note -= 12
        return note

    def candidates_for_note(self, note: int) -> List[KeyCombo]:
        fitted = self.fit_note(note)
        rel = fitted - self.cfg.base_midi_c
        octave = rel // 12
        pc = rel % 12
        _degree, modifier, natural_idx = CHROMATIC_DEGREES[pc]
        key = self.cfg.base_keys_21[octave * 7 + natural_idx]
        mods: Tuple[str, ...] = (modifier,) if modifier is not None else ()
        return [KeyCombo(mods, key).normalized()]

    def _score_notes(self, notes: Sequence[NoteEvent]) -> List[NoteChoice]:
        if not notes:
            return []

        original_pitches = [n.note for n in notes]
        low_original = min(original_pitches)
        high_original = max(original_pitches)
        global_shift = self.choose_global_shift(original_pitches)

        seen_pitch_classes: Set[int] = set()
        scored: List[NoteChoice] = []

        for ev in sorted(notes, key=lambda x: x.note):
            shifted = ev.note + global_shift
            fitted = self.fit_note(shifted)
            pc = fitted % 12
            score = 0.0

            if self.cfg.preserve_lowest and ev.note == low_original:
                score += 100.0
            if self.cfg.preserve_highest and ev.note == high_original:
                score += 95.0
            if pc not in seen_pitch_classes:
                score += 20.0
                seen_pitch_classes.add(pc)

            # Mild velocity influence
            score += ev.velocity / 16.0

            # Mild preference toward mid-window notes to reduce extreme folding chaos
            low, high = self.window_bounds()
            center = (low + high) / 2.0
            score -= abs(fitted - center) / 24.0

            scored.append(
                NoteChoice(
                    original_note=ev.note,
                    fitted_note=fitted,
                    velocity=ev.velocity,
                    candidates=self.candidates_for_note(fitted),
                    score=score,
                )
            )

        return scored

    def map_batch(self, batch: Sequence[NoteEvent]) -> Tuple[List[KeyCombo], List[KeyCombo], List[str]]:
        """
        Returns:
            main_combos: main chord notes to send immediately
            overflow_roll: extra notes to send as a fast roll (if enabled)
            debug_lines: mapping summary
        """
        choices = self._score_notes(batch)
        debug_lines: List[str] = []

        if not choices:
            return [], [], debug_lines

        # Higher priority first
        choices.sort(key=lambda c: (-c.score, c.fitted_note, c.original_note))

        main_limit = max(1, int(self.cfg.max_chord_notes))
        overflow_limit = max(0, int(self.cfg.overflow_roll_limit))

        selected: List[Tuple[NoteChoice, KeyCombo]] = []
        overflow: List[Tuple[NoteChoice, KeyCombo]] = []
        used_base_keys: Set[str] = set()
        used_exact: Set[KeyCombo] = set()
        modifier_counts: Dict[Tuple[str, ...], int] = {}

        for choice in choices:
            ranked_candidates = list(choice.candidates)

            def candidate_cost(combo: KeyCombo) -> float:
                if combo.key in used_base_keys:
                    return 1000.0
                cost = 0.0
                if combo.modifiers:
                    cost += 1.0
                if self.cfg.prefer_existing_modifier_group and modifier_counts.get(combo.modifiers, 0) > 0:
                    cost -= 0.35
                return cost

            ranked_candidates.sort(key=candidate_cost)

            picked: Optional[KeyCombo] = None
            for combo in ranked_candidates:
                if combo in used_exact:
                    picked = None
                    break
                if combo.key in used_base_keys:
                    continue
                picked = combo
                break

            if picked is None:
                # Could not place without a base-key collision
                continue

            if len(selected) < main_limit:
                selected.append((choice, picked))
                used_base_keys.add(picked.key)
                used_exact.add(picked)
                modifier_counts[picked.modifiers] = modifier_counts.get(picked.modifiers, 0) + 1
            elif self.cfg.enable_overflow_roll and len(overflow) < overflow_limit:
                # Keep overflow separate; base key collision is still avoided with main notes
                if picked.key not in used_base_keys:
                    overflow.append((choice, picked))
                    used_base_keys.add(picked.key)
                    used_exact.add(picked)
                    modifier_counts[picked.modifiers] = modifier_counts.get(picked.modifiers, 0) + 1

        # Order the main notes by fitted pitch for a musical chord shape
        selected.sort(key=lambda x: x[0].fitted_note)
        overflow.sort(key=lambda x: x[0].fitted_note)

        main_combos = [combo for _choice, combo in selected]
        overflow_roll = [combo for _choice, combo in overflow]

        if self.cfg.debug:
            debug_lines.append("Incoming notes: " + ", ".join(str(ev.note) for ev in sorted(batch, key=lambda x: x.note)))
            debug_lines.append("Main combos:    " + ", ".join(combo_to_text(c) for c in main_combos))
            if overflow_roll:
                debug_lines.append("Overflow roll:  " + ", ".join(combo_to_text(c) for c in overflow_roll))

        return main_combos, overflow_roll, debug_lines


# ----------------------------
# Virtual keyboard emitter
# ----------------------------

def combo_to_text(combo: KeyCombo) -> str:
    if combo.modifiers:
        return "+".join([m.upper() for m in combo.modifiers] + [combo.key.upper()])
    return combo.key.upper()


class FastPressEmitter:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.ui = self._build_uinput()

    def _build_uinput(self) -> UInput:
        capabilities: Set[int] = set()
        for name in self.cfg.base_keys_21:
            capabilities.add(key_name_to_code(name))
        capabilities.add(key_name_to_code(self.cfg.sharp_modifier))
        capabilities.add(key_name_to_code(self.cfg.flat_modifier))
        return UInput({e.EV_KEY: sorted(capabilities)}, name="wwm-midi-virtual-keyboard")

    def close(self) -> None:
        self.ui.close()

    def _press(self, code: int) -> None:
        self.ui.write(e.EV_KEY, code, 1)

    def _release(self, code: int) -> None:
        self.ui.write(e.EV_KEY, code, 0)

    def _syn(self) -> None:
        self.ui.syn()

    def _sleep_ms(self, ms: float) -> None:
        if ms > 0:
            time.sleep(ms / 1000.0)

    def _tap_group(self, combos: Sequence[KeyCombo]) -> None:
        if not combos:
            return
        modifiers = combos[0].modifiers
        base_keys = [c.key for c in combos]

        # Press modifier(s) first, sync, then wait before pressing base keys.
        # This ensures the game sees modifier state before key-down.
        if modifiers:
            for mod in modifiers:
                self._press(key_name_to_code(mod))
            self._syn()
            self._sleep_ms(self.cfg.modifier_pre_hold_ms)

        # Press all base keys in one batched keydown sync
        for key_name in base_keys:
            self._press(key_name_to_code(key_name))
        self._syn()

        self._sleep_ms(self.cfg.tap_hold_ms)

        # Release all base keys in one batched keyup sync
        for key_name in reversed(base_keys):
            self._release(key_name_to_code(key_name))
        self._syn()

        # Release modifiers after a post-hold so game sees key-up while mod is still active
        if modifiers:
            self._sleep_ms(self.cfg.modifier_post_hold_ms)
            for mod in reversed(modifiers):
                self._release(key_name_to_code(mod))
            self._syn()

    def emit_chord(self, combos: Sequence[KeyCombo], overflow_roll: Sequence[KeyCombo]) -> None:
        # Group by modifier set while preserving pitch order from input
        groups: "OrderedDict[Tuple[str, ...], List[KeyCombo]]" = OrderedDict()
        for combo in combos:
            groups.setdefault(combo.modifiers, []).append(combo)

        # Send groups in this order: no modifiers first, then shift/ctrl groups
        ordered_keys = sorted(groups.keys(), key=lambda mods: (len(mods), mods))
        for idx, mods in enumerate(ordered_keys):
            self._tap_group(groups[mods])
            if idx != len(ordered_keys) - 1:
                self._sleep_ms(self.cfg.group_gap_ms)

        # Overflow notes: quick roll, one combo at a time
        for combo in overflow_roll:
            self._tap_group([combo])
            self._sleep_ms(self.cfg.overflow_roll_gap_ms)


# ----------------------------
# MIDI callback bridge
# ----------------------------

class LiveMidiBridge:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.mapper = ChordMapper(cfg)
        self.emitter = FastPressEmitter(cfg)

        self.queue: Deque[NoteEvent] = deque()
        self.queue_lock = threading.Lock()
        self.stop_event = threading.Event()

        self.midi_in = rtmidi.MidiIn()
        self.midi_in.ignore_types(sysex=True, timing=True, active_sense=True)

        self.worker = threading.Thread(target=self._worker_loop, daemon=True)

    def list_ports(self) -> List[str]:
        return self.midi_in.get_ports()

    def open_port(self) -> None:
        ports = self.list_ports()
        if not ports:
            raise RuntimeError("No MIDI input ports found.")

        selected_index: Optional[int] = None

        if self.cfg.midi_port_substring:
            needle = self.cfg.midi_port_substring.lower()
            for idx, name in enumerate(ports):
                if needle in name.lower():
                    selected_index = idx
                    break

        if selected_index is None:
            if not (0 <= self.cfg.midi_port_index < len(ports)):
                raise RuntimeError(
                    f"Invalid midi_port_index={self.cfg.midi_port_index}; available ports: {ports}"
                )
            selected_index = self.cfg.midi_port_index

        self.midi_in.open_port(selected_index)
        self.midi_in.set_callback(self._midi_callback)

        print(f"[INFO] Opened MIDI port #{selected_index}: {ports[selected_index]}")

    def _midi_callback(self, event, data=None) -> None:
        message, _delta_time = event
        if not message:
            return

        status = message[0] & 0xF0
        now = time.monotonic()

        # Note On
        if status == 0x90 and len(message) >= 3:
            note = int(message[1])
            velocity = int(message[2])
            if velocity > 0:
                with self.queue_lock:
                    self.queue.append(NoteEvent(note=note, velocity=velocity, t=now))
            return

        # Note Off or velocity-zero Note On are ignored in fast-press mode.
        # Sustain pedal can be added later if you decide to repurpose it.

    def start(self) -> None:
        self.open_port()
        self.worker.start()
        print("[INFO] Bridge running. Press Ctrl+C to stop.")

    def stop(self) -> None:
        self.stop_event.set()
        try:
            self.midi_in.cancel_callback()
        except Exception:
            pass
        try:
            self.midi_in.close_port()
        except Exception:
            pass
        self.emitter.close()

    def _drain_batch(self) -> List[NoteEvent]:
        with self.queue_lock:
            items = list(self.queue)
            self.queue.clear()
        return items

    def _worker_loop(self) -> None:
        batch_deadline: Optional[float] = None
        window_sec = self.cfg.chord_window_ms / 1000.0

        while not self.stop_event.is_set():
            now = time.monotonic()

            with self.queue_lock:
                has_pending = bool(self.queue)

            if has_pending and batch_deadline is None:
                batch_deadline = now + window_sec

            if batch_deadline is not None and now >= batch_deadline:
                batch = self._drain_batch()
                batch_deadline = None

                if batch:
                    main_combos, overflow_roll, debug_lines = self.mapper.map_batch(batch)
                    if self.cfg.debug:
                        for line in debug_lines:
                            print("[DEBUG]", line)
                    if main_combos or overflow_roll:
                        self.emitter.emit_chord(main_combos, overflow_roll)

            time.sleep(0.001)


# ----------------------------
# CLI
# ----------------------------

def print_ports() -> None:
    midi_in = rtmidi.MidiIn()
    ports = midi_in.get_ports()
    if not ports:
        print("No MIDI input ports found.")
        return
    print("Available MIDI input ports:")
    for idx, name in enumerate(ports):
        print(f"  [{idx}] {name}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Where Winds Meet live MIDI bridge")
    parser.add_argument("--config", type=Path, default=Path("wwm_config.example.json"))
    parser.add_argument("--list-ports", action="store_true")
    args = parser.parse_args()

    if args.list_ports:
        print_ports()
        return 0

    cfg = load_config(args.config)
    bridge = LiveMidiBridge(cfg)

    def _handle_sigint(_signum, _frame):
        print("\n[INFO] Stopping bridge...")
        bridge.stop()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _handle_sigint)
    signal.signal(signal.SIGTERM, _handle_sigint)

    bridge.start()

    try:
        while True:
            time.sleep(1)
    finally:
        bridge.stop()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())