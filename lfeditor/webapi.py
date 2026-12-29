"""Thin, Qt-free API the web frontend drives under Pyodide.

Holds the open document and exposes byte-level get/set plus name resolution, so the JavaScript UI
never has to know the sysex format — it just reads the schema (`lfeditor.schema`) and calls these
helpers. All edits mutate a frame's decoded `values`, so `save()` re-encodes byte-exact, exactly
like the desktop editor.
"""
from __future__ import annotations

from .codec import Dump
from .text import decode_ascii, encode_ascii


class Session:
    """One open .syx document for the web editor."""

    def __init__(self):
        self.dump: Dump | None = None
        self.dirty = False

    # ---- document ----
    def load(self, data) -> dict:
        self.dump = Dump.from_bytes(bytes(data))
        self.dirty = False
        return self.counts()

    def save(self) -> bytes:
        return self.dump.to_bytes() if self.dump else b""

    def counts(self) -> dict:
        return dict(self.dump.counts()) if self.dump else {}

    # ---- frames of a record type, in file order ----
    def _frames(self, type_: int):
        if self.dump is None:
            return []
        return [f for f in self.dump.frames if f.type == type_]

    def count(self, type_: int) -> int:
        return len(self._frames(type_)) if self.dump else 0

    def _values(self, type_: int, idx: int):
        frames = self._frames(type_)
        if 0 <= idx < len(frames):
            return frames[idx].values
        return None

    # ---- scalar byte access (the generic field renderers use these) ----
    def get(self, type_: int, idx: int, off: int) -> int:
        v = self._values(type_, idx)
        return v[off] if v is not None and 0 <= off < len(v) else 0

    def set(self, type_: int, idx: int, off: int, val: int) -> None:
        v = self._values(type_, idx)
        if v is not None and 0 <= off < len(v) and v[off] != (val & 0xFF):
            v[off] = val & 0xFF
            self.dirty = True

    # ---- fixed-width ASCII strings (name/nick/labels) ----
    def get_str(self, type_: int, idx: int, off: int, length: int) -> str:
        v = self._values(type_, idx)
        return decode_ascii(v, off, length) if v is not None else ""

    def set_str(self, type_: int, idx: int, off: int, length: int, text: str) -> None:
        v = self._values(type_, idx)
        if v is None or not (0 <= off and 0 < length <= len(v) - off):
            return
        new = encode_ascii(text, length)
        if v[off:off + length] != new:
            v[off:off + length] = new
            self.dirty = True

    # ---- name lists for pickers / record rails (e.g. "012: Lead Tone") ----
    def names(self, type_: int, name_off: int = 0, name_len: int = 16) -> list:
        out = []
        for n, f in enumerate(self._frames(type_)):
            nm = decode_ascii(f.values, name_off, name_len).strip() or "(no name)"
            out.append(f"{n + 1:03d}: {nm}")
        return out

    def raw_names(self, type_: int, name_off: int = 0, name_len: int = 16) -> list:
        """Just the stripped names (no "NNN: " prefix) — for the IA-state grid's `NN- [###]Name`."""
        return [decode_ascii(f.values, name_off, name_len).strip() for f in self._frames(type_)]

    # ---- command table (mirrors ui/fields.py::CommandTableField, so the web table is 1:1) ----
    def channel_names(self) -> list:
        """The 16 MIDI channels as the command table's MIDI column shows them: "N: Device" (or "N")."""
        from .model.config import channel_names
        return [f"{ch + 1}: {nm}" if nm else str(ch + 1)
                for ch, nm in enumerate(channel_names(self.dump))]

    def midi_msg_types(self) -> dict:
        from .model.preset import MIDI_MSG_TYPES
        return {str(k): v for k, v in MIDI_MSG_TYPES.items()}

    def func_midi(self) -> int:
        from .model.preset import FUNC_MIDI
        return FUNC_MIDI

    def decode_command(self, func: int, b1: int, b2: int, b3: int) -> str:
        from .model.preset import decode_command
        return decode_command(func, b1, b2, b3)

    # ---- label grids stored in a sibling extension record (PresetExt9/10, SongExt11) ----
    def _frame(self, type_: int, idx: int):
        fr = self._frames(type_)
        return fr[idx] if 0 <= idx < len(fr) else None

    def _ext_frame(self, parent_type: int, parent_idx: int, ext_type: int):
        p = self._frame(parent_type, parent_idx)
        if p is None:
            return None
        return next((f for f in self._frames(ext_type) if f.rec_num == p.rec_num), None)

    def ext_label(self, parent_type: int, parent_idx: int, ext_type: int, i: int, width: int = 8) -> str:
        ext = self._ext_frame(parent_type, parent_idx, ext_type)
        return decode_ascii(ext.values, i * width, width) if ext is not None else ""

    def set_ext_label(self, parent_type: int, parent_idx: int, ext_type: int, i: int, text: str,
                      width: int = 8) -> bool:
        ext = self._ext_frame(parent_type, parent_idx, ext_type)
        if ext is None or not (0 <= i and 0 < width <= len(ext.values) - i * width):
            return False
        new = encode_ascii(text, width)
        seg = slice(i * width, i * width + width)
        if ext.values[seg] != new:
            ext.values[seg] = new
            self.dirty = True
        return True

    # ---- Pages: "IA Map to use for display" (shared with the desktop: name_sync.py) ----
    @staticmethod
    def _display_choice(choice: str):
        from . import name_sync
        if choice in (name_sync.DISPLAY_MAP_AUTO, name_sync.DISPLAY_MAP_NONE,
                      name_sync.DISPLAY_MAP_PRESET):
            return choice
        try:
            return int(choice)
        except (TypeError, ValueError):
            return name_sync.DISPLAY_MAP_AUTO

    def _preset(self, preset_idx):
        """The Preset record at `preset_idx` (0-based, as the browser tracks it), or None."""
        recs = self.dump.records(1) if self.dump else []
        return recs[preset_idx] if isinstance(preset_idx, int) and 0 <= preset_idx < len(recs) else None

    def display_names(self, choice: str = "auto", force_ia_map: int = 0, preset_idx: int = -1) -> list:
        """The 60 labels for the Pages tab's IA Slot choices under the chosen display map."""
        from . import name_sync
        return name_sync.display_names(self.dump if self.dump is not None else Dump(),
                                       self._display_choice(choice), int(force_ia_map),
                                       self._preset(preset_idx))

    def display_map_options(self, preset_idx: int = -1) -> list:
        """[[choice, label, enabled], …] for the display-map picker; choice is a string for the browser."""
        from . import name_sync
        return [[str(c), label, enabled] for c, label, enabled
                in name_sync.display_map_options(self.dump, self._preset(preset_idx))]

    # ---- Pages: button-function labels ----
    def page_names(self) -> list[str]:
        from .name_sync import page_names
        return page_names(self.dump) if self.dump is not None else []

    def decode_button(self, byte: int) -> str:
        from .model.page import decode_button_function
        return decode_button_function(byte)

    # ---- whole-record copy / paste / clear (reuses ui-free record_ops) ----
    def _record(self, type_: int, idx: int):
        recs = self.dump.records(type_) if self.dump else []
        return recs[idx] if 0 <= idx < len(recs) else None

    def copy_record(self, type_: int, idx: int) -> bool:
        from .ui import record_ops
        rec = self._record(type_, idx)
        if rec is None:
            return False
        self._clip = record_ops.snapshot(self.dump, rec, type_)
        return True

    def can_paste(self, type_: int, idx: int) -> bool:
        from .ui import record_ops
        return record_ops.can_paste(getattr(self, "_clip", None), self._record(type_, idx), type_)

    def paste_record(self, type_: int, idx: int) -> bool:
        from .ui import record_ops
        rec = self._record(type_, idx)
        ok = rec is not None and record_ops.apply_paste(self.dump, rec, type_, getattr(self, "_clip", None))
        if ok:
            self.dirty = True
        return bool(ok)

    def clear_record(self, type_: int, idx: int) -> bool:
        from .ui import record_ops
        rec = self._record(type_, idx)
        if rec is None:
            return False
        record_ops.reset_record(self.dump, rec, type_)
        self.dirty = True
        return True

    def clear_labels(self, ext_type: int) -> int:
        n = 0
        for f in self._frames(ext_type):
            for i in range(len(f.values)):
                f.values[i] = 0
            n += 1
        if n:
            self.dirty = True
        return n

    def multi_apply(self, type_: int, offset: int, bitmask: int, on: bool, lo: int, hi: int) -> int:
        """Set/clear one flag bit across every record whose 1-based number is in [lo, hi]."""
        changed = 0
        if self.dump is None:
            return 0
        for rec in self.dump.records(type_):
            if lo <= rec.number <= hi and offset < len(rec.values):
                v = rec.values[offset]
                nv = (v | bitmask) if on else (v & ~bitmask & 0xFF)
                if nv != v:
                    rec.values[offset] = nv
                    changed += 1
        if changed:
            self.dirty = True
        return changed

    # ---- raw byte view ----
    def raw_bytes(self, type_: int, idx: int) -> list:
        v = self._values(type_, idx)
        return list(v) if v is not None else []

    # ---- search / find ----
    def find(self, text: str = "", types=None, num_min: int = 1, num_max: int = 99999,
             channel=None, msgtype=None, number=None, first_only: bool = False) -> list:
        from . import search
        if self.dump is None:
            return []
        ms = search.search(self.dump, text=text, types=types, num_min=num_min, num_max=num_max,
                            channel=channel, msgtype=msgtype, number=number, first_only=first_only)
        return [{"type": m.type_, "type_name": m.type_name, "number": m.number,
                 "name": m.name, "where": m.where, "detail": m.detail} for m in ms]

    def find_csv(self, text: str = "", types=None, num_min: int = 1, num_max: int = 99999,
                 channel=None, msgtype=None, number=None, first_only: bool = False) -> str:
        """The Find results as CSV — same format as the desktop's 'Export results (CSV)…'."""
        from . import search
        if self.dump is None:
            return search.results_csv([])
        ms = search.search(self.dump, text=text, types=types, num_min=num_min, num_max=num_max,
                            channel=channel, msgtype=msgtype, number=number, first_only=first_only)
        return search.results_csv(ms)

    # ---- CSV import / export + reports (reuses ui-free csvio) ----
    def export_text(self, kind: str) -> str:
        from . import csvio
        if self.dump is None:
            return ""
        return csvio.export_text(self.dump, kind)

    def import_text(self, kind: str, text: str) -> dict:
        from . import csvio
        if self.dump is None:
            return {"applied": 0, "warnings": ["no document open"]}
        applied, warnings = csvio.import_text(self.dump, kind, text)
        if applied:
            self.dirty = True
        return {"applied": applied, "warnings": warnings}

    def report_text(self, kind: str) -> str:
        from . import csvio
        if self.dump is None:
            return ""
        return csvio.report_text(self.dump, kind)

    # ---- Quick Repeated Command Programmer ----
    def quick_apply(self, area: str, row: int, lo: int, hi: int, command, pc_increment: bool = False) -> int:
        from . import quickprog
        n = quickprog.apply_command(self.dump, area, row, lo, hi, list(command), pc_increment)
        if n:
            self.dirty = True
        return n

    # ---- Re-order Records ----
    def move_record(self, type_: int, src_num: int, dst_num: int, sync_refs: bool = True) -> dict:
        from . import reorder
        if self.dump is None:
            return {}
        res = reorder.move_record(self.dump, type_, src_num, dst_num, sync_refs)
        self.dirty = True
        return dict(res) if isinstance(res, dict) else {}

    # ---- WebSerial device bridge --------------------------------------------------------------
    # The browser can't drive blocking serial I/O under Pyodide, so the JS side (web/serial.js)
    # does the async navigator.serial reads/writes while these helpers keep every *byte* of the
    # protocol in Python (comms/protocol.py), the single hardware-confirmed source of truth.
    def dev_handshake(self) -> bytes:
        from .comms.protocol import handshake_frame
        return handshake_frame()

    def dev_valid_handshake(self, raw) -> bool:
        from .comms.protocol import valid_handshake_reply
        return valid_handshake_reply(bytes(raw))

    def dev_begin_pull(self) -> _DevicePull:
        return _DevicePull(self)

    def dev_session(self) -> bytes:
        from .comms.protocol import session_frame
        return session_frame()

    def dev_exit(self) -> bytes:
        from .comms.protocol import exit_frame
        return exit_frame()

    def dev_read_command(self, x: int) -> bytes:
        from .comms.protocol import read_command
        return read_command(x)

    def dev_read_cmds(self) -> list:
        """[[get_command, record_type, record_len_bytes], …] — what JS streams and how to slice."""
        from .comms.protocol import FOOT_READ_CMDS
        return [[x, rt, rl] for x, (rt, rl) in FOOT_READ_CMDS.items()]

    def dev_per_record_cmds(self) -> list:
        """[[cmd, record_type, count], …] — the 2013-editor-style per-record read path for
        Song/Setlist/IASwitch (see comms/protocol.py FOOT_PER_RECORD_CMDS). Used as a fallback
        when a device does not answer the bulk get-commands for those types."""
        from .comms.protocol import FOOT_PER_RECORD_CMDS
        return [[cmd, rt, count] for cmd, (rt, count) in FOOT_PER_RECORD_CMDS.items()]

    def dev_per_record_command(self, cmd: int, rec_num: int) -> bytes:
        from .comms.protocol import per_record_read_command
        return per_record_read_command(cmd, rec_num)

    def _apply_device_frames(self, incoming) -> None:
        """Overlay device records onto the open document, matching the desktop's From LF+.

        Records the device did not send are kept. An overlay never clears unsaved edits, and marks
        the document unsaved when it alters it. With no document open the read becomes the document,
        unsaved because nothing on disk holds it yet."""
        if self.dump is None:
            self.dump = Dump(frames=list(incoming))
            self.dirty = True
        else:
            by_key = {(f.type, f.rec_num): f for f in incoming}
            seen = set()
            for i, frame in enumerate(self.dump.frames):
                key = (frame.type, frame.rec_num)
                repl = by_key.get(key)
                if repl is not None:
                    if repl.to_bytes() != frame.to_bytes():
                        self.dirty = True
                    self.dump.replace_frame(i, repl)
                    seen.add(key)
            for frame in incoming:
                key = (frame.type, frame.rec_num)
                if key not in seen:
                    self.dump.frames.append(frame)
                    self.dirty = True

    def dev_write_frame(self, type_: int, idx: int) -> bytes:
        """The .syx write frame for one record, to send back to the device (gated in the UI)."""
        frs = self._frames(type_)
        return bytes(frs[idx].to_bytes()) if 0 <= idx < len(frs) else b""

    # ---- live expression-pedal calibration (Hardware/Exp Pedals "Live Calibrate…") ----
    # Mirrors the desktop's lfeditor/ui/live_pedals.py: the read side (live_view_start_frame,
    # parse_live_positions) is trivial byte-slicing reimplemented directly in JS to avoid a
    # Pyodide round-trip on every streamed frame; only the write — which needs the exact
    # confirmed byte sequence from comms/protocol.write_records_live — goes through Python.
    def dev_live_view_start_frame(self) -> bytes:
        from .comms.protocol import live_view_start_frame
        return live_view_start_frame()

    def _calibration_frames(self):
        from .model.expedal import CALIBRATION_MAX_OFF, CALIBRATION_MIN_OFF, NUM_PEDALS
        frames = sorted(self._frames(4), key=lambda f: f.rec_num)
        required = max(CALIBRATION_MIN_OFF, CALIBRATION_MAX_OFF) + 2 * NUM_PEDALS
        if [f.rec_num for f in frames] != [0, 1] or len(frames[0].values) < required:
            return []
        return frames

    def dev_can_calibrate(self) -> bool:
        return bool(self._calibration_frames())

    def dev_set_calibration(self, pedal_index: int, lo: int, hi: int) -> None:
        """Write the swept min/max for one pedal into Config record #0's calibration block —
        same offsets the desktop dialog writes (model/expedal.py)."""
        from .model.expedal import CALIBRATION_MAX_OFF, CALIBRATION_MIN_OFF
        frames = self._calibration_frames()
        if not frames:
            raise ValueError("Live calibration needs Config records 0 and 1")
        v = frames[0].values
        v[CALIBRATION_MAX_OFF + 2 * pedal_index] = hi & 0xFF
        v[CALIBRATION_MAX_OFF + 2 * pedal_index + 1] = (hi >> 8) & 0xFF
        v[CALIBRATION_MIN_OFF + 2 * pedal_index] = lo & 0xFF
        v[CALIBRATION_MIN_OFF + 2 * pedal_index + 1] = (lo >> 8) & 0xFF
        self.dirty = True

    def dev_write_live_calibration(self) -> bytes:
        """The exact byte sequence the original editor sends to save calibration while the live
        stream is running: a single 0xFF prelude, then both Config record frames back-to-back
        (record #0 carries the calibration; #1 is written unchanged). No CC/CA around this —
        see comms/protocol.write_records_live for why."""
        from .comms.protocol import LIVE_WRITE_PRELUDE
        frames = self._calibration_frames()
        if not frames:
            raise ValueError("Live calibration needs Config records 0 and 1")
        return LIVE_WRITE_PRELUDE + b"".join(bytes(f.to_bytes()) for f in frames)


class _DevicePull:
    """Stage a WebSerial read until the browser has finished collecting replies."""

    def __init__(self, session: Session):
        self._session = session
        self._original = session.dump
        self._original_bytes = session.save()
        self._incoming = Dump()

    def ingest_bulk(self, rtype: int, rlen: int, raw) -> bool:
        from .comms.protocol import DEFAULT_MODEL, _synth_frame, split_bulk_records
        records = split_bulk_records(bytes(raw), rtype, rlen)
        for index, values in enumerate(records):
            self._incoming.frames.append(_synth_frame(rtype, index, values, DEFAULT_MODEL))
        return bool(records)

    def ingest_record(self, rtype: int, number: int, raw) -> bool:
        from .comms.protocol import DEFAULT_MODEL, matching_record_reply
        frame = matching_record_reply(bytes(raw), rtype, number, DEFAULT_MODEL)
        if frame is None:
            return False
        self._incoming.frames.append(frame)
        return True

    def finish(self) -> dict:
        session = self._session
        if not self._incoming.frames:
            raise ValueError("No records received. The open document was kept.")
        if session.dump is not self._original or session.save() != self._original_bytes:
            raise ValueError("The document changed during the read. The open document was kept.")
        session._apply_device_frames(self._incoming.frames)
        return session.counts()
