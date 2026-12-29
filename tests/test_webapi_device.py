"""The webapi WebSerial bridge (Session.dev_*), which web/serial.js drives from the browser.

The browser does the async navigator.serial I/O; every *byte* of the protocol comes from these
helpers. These tests pin the bridge to comms/protocol.py (the hardware-confirmed source of truth)
and simulate the device's read stream the same way serial.js slices it, so the only thing left to
verify on real hardware is the transport itself.
"""
import pathlib

import pytest

from conftest import requires_rjm

from lfeditor.codec import Dump
from lfeditor.codec.frame import TYPE_NAMES
from lfeditor.comms.protocol import (
    DEFAULT_MODEL,
    FOOT_PER_RECORD_CMDS,
    FOOT_READ_CMDS,
    exit_frame,
    handshake_frame,
    per_record_read_command,
    read_command,
    session_frame,
)
from lfeditor.webapi import Session

ROOT = pathlib.Path(__file__).resolve().parent.parent
FACTORY = ROOT / "lfeditor" / "resources" / "factory" / "Factory_Defaults12.syx"
# The real-hardware reference dump (read-only): unlike the factory files it contains every
# record type the device's read commands expose, including the ext records.
RJM = ROOT / "reference" / "sysex_dumps" / "RJM.syx"


def _loaded_session() -> Session:
    s = Session()
    s.load(FACTORY.read_bytes())
    return s


# ---- control / request frames: byte-parity with comms.protocol ----

def test_control_frames_match_protocol():
    s = Session()
    assert bytes(s.dev_handshake()) == handshake_frame()
    assert bytes(s.dev_session()) == session_frame()
    assert bytes(s.dev_exit()) == exit_frame()
    for x in FOOT_READ_CMDS:
        assert bytes(s.dev_read_command(x)) == read_command(x)


def test_frames_are_wellformed_sysex_for_the_foot():
    s = Session()
    for frame in (s.dev_handshake(), s.dev_session(), s.dev_exit(), s.dev_read_command(0x05)):
        b = bytes(frame)
        assert b[:4] == bytes([0xF0, 0x00, 0x00, DEFAULT_MODEL]) and b[-1] == 0xF7


def test_dev_read_cmds_matches_the_confirmed_command_table():
    got = {int(x): (int(rt), int(rl)) for x, rt, rl in Session().dev_read_cmds()}
    assert got == FOOT_READ_CMDS


@requires_rjm
def test_read_cmd_record_lengths_match_decoded_lengths():
    # serial.js slices the device stream into rlen-sized records; rlen must equal the codec's
    # decoded value-count for that record type or every slice would be misaligned.
    dump = Dump.from_file(str(RJM))
    by_type = {}
    for f in dump.frames:
        by_type.setdefault(f.type, len(f.values))
    for _cmd, (rtype, rlen) in FOOT_READ_CMDS.items():
        assert rtype in by_type, f"record type {rtype} missing from the RJM reference dump"
        assert by_type[rtype] == rlen, f"record type {rtype}: codec {by_type[rtype]} != table {rlen}"


# ---- the pull path: device stream -> dev_load, sliced exactly as serial.js does ----

def _slice_like_serial_js(data: bytes, rlen: int) -> list[list[int]]:
    if len(data) % rlen == 1:  # trailing status byte
        data = data[:-1]
    n = len(data) // rlen
    return [list(data[i * rlen:(i + 1) * rlen]) for i in range(n)]


@requires_rjm
def test_dev_load_round_trips_a_simulated_device_read():
    src = Dump.from_file(str(RJM))
    records_by_type = {}
    for _cmd, (rtype, rlen) in FOOT_READ_CMDS.items():
        frames = [f for f in src.frames if f.type == rtype]
        if not frames:
            continue
        # what the device streams for this get-command: count*rlen bytes + 1 status byte
        stream = b"".join(bytes(f.values) for f in frames) + b"\x00"
        records_by_type[rtype] = _slice_like_serial_js(stream, rlen)

    s = Session()
    counts = s.dev_load(records_by_type)
    assert not s.dirty  # a fresh device read is the open document, not an unsaved edit

    for rtype, lists in records_by_type.items():
        got = [list(f.values) for f in s.dump.frames if f.type == rtype]
        assert got == lists, f"record type {rtype} did not survive dev_load"
        assert counts.get(TYPE_NAMES[rtype]) == len(lists)

    # and the loaded document re-encodes: Save after a device pull must work
    assert s.save()[:1] == b"\xf0"


# ---- the write path: dev_write_frame is a valid frame that decodes back to the record ----

def test_dev_write_frame_decodes_back_to_the_same_record():
    s = _loaded_session()
    for rtype in (1, 4, 8):  # Preset, Config, IAMap — all in the device's exposed set
        idx = 0
        frame_bytes = bytes(s.dev_write_frame(rtype, idx))
        assert frame_bytes[:1] == b"\xf0" and frame_bytes[-1:] == b"\xf7"
        parsed = Dump.from_bytes(frame_bytes)
        assert len(parsed.frames) == 1
        f = parsed.frames[0]
        assert f.type == rtype
        assert list(f.values) == list(s._frames(rtype)[idx].values)


def test_dev_write_frame_out_of_range_is_empty():
    s = _loaded_session()
    assert bytes(s.dev_write_frame(1, 9999)) == b""
    assert bytes(s.dev_write_frame(1, -1)) == b""


# ---- live expression-pedal calibration ----

def test_dev_live_view_start_frame_matches_protocol():
    from lfeditor.comms.protocol import live_view_start_frame
    assert bytes(Session().dev_live_view_start_frame()) == live_view_start_frame()


def test_dev_set_calibration_writes_the_right_offsets():
    from lfeditor.model.expedal import CALIBRATION_MAX_OFF, CALIBRATION_MIN_OFF
    s = _loaded_session()
    s.dirty = False
    s.dev_set_calibration(2, lo=100, hi=900)
    v = s._frames(4)[0].values
    assert v[CALIBRATION_MAX_OFF + 4] == 900 & 0xFF
    assert v[CALIBRATION_MAX_OFF + 5] == (900 >> 8) & 0xFF
    assert v[CALIBRATION_MIN_OFF + 4] == 100 & 0xFF
    assert v[CALIBRATION_MIN_OFF + 5] == (100 >> 8) & 0xFF
    assert s.dirty


def test_dev_write_live_calibration_is_prelude_plus_both_config_frames():
    from lfeditor.comms.protocol import LIVE_WRITE_PRELUDE
    s = _loaded_session()
    s.dev_set_calibration(0, lo=50, hi=1000)
    got = bytes(s.dev_write_live_calibration())
    frames = s._frames(4)
    expected = LIVE_WRITE_PRELUDE + b"".join(bytes(f.to_bytes()) for f in frames)
    assert got == expected
    assert got[:1] == LIVE_WRITE_PRELUDE
    # each record frame inside is well-formed sysex
    body = got[1:]
    assert body.count(b"\xf7") == len(frames)


# ---- the per-record path: Song/Setlist/IASwitch, confirmed on hardware 2026-07-15 ----

def test_dev_per_record_cmds_matches_the_confirmed_command_table():
    got = {int(cmd): (int(rt), int(count)) for cmd, rt, count in Session().dev_per_record_cmds()}
    assert got == FOOT_PER_RECORD_CMDS


def test_dev_per_record_command_matches_protocol():
    s = Session()
    for cmd in FOOT_PER_RECORD_CMDS:
        for rec_num in (0, 1, 253):
            assert bytes(s.dev_per_record_command(cmd, rec_num)) == per_record_read_command(cmd, rec_num)


def test_dev_ingest_per_record_creates_a_document_if_none_open():
    factory = Dump.from_file(str(FACTORY))
    song0 = next(f for f in factory.frames if f.type == 2 and f.rec_num == 0)
    s = Session()
    assert s.dump is None
    ok = s.dev_ingest_per_record(song0.to_bytes())
    assert ok is True
    assert s.dump is not None
    got = next(f for f in s.dump.frames if f.type == 2 and f.rec_num == 0)
    assert got.values == song0.values


def test_dev_ingest_per_record_merges_into_an_open_document_and_replaces_by_key():
    s = _loaded_session()
    factory = Dump.from_file(str(FACTORY))
    song0 = next(f for f in factory.frames if f.type == 2 and f.rec_num == 0)
    before = len([f for f in s.dump.frames if f.type == 2])
    assert s.dev_ingest_per_record(song0.to_bytes()) is True
    after = [f for f in s.dump.frames if f.type == 2]
    assert len(after) == before  # factory session already has this Song rec_num — replaced, not duplicated

    # a genuinely new (type, rec_num) key appends instead of replacing: patch the on-wire
    # rec_num nibbles directly to a slot the factory dump doesn't have (Song's 2-nibble field
    # sits at bytes 7-8, per TYPE_LAYOUT; the factory dump already fills 0..253, so anything
    # higher is guaranteed new — this is a synthetic probe of the merge logic, not a real device
    # record number)
    raw = bytearray(song0.to_bytes())
    new_num = 254
    raw[7], raw[8] = (new_num >> 4) & 0xF, new_num & 0xF
    assert s.dev_ingest_per_record(bytes(raw)) is True
    assert len([f for f in s.dump.frames if f.type == 2]) == before + 1
    assert any(f.type == 2 and f.rec_num == new_num for f in s.dump.frames)


def test_dev_ingest_per_record_rejects_garbage():
    s = _loaded_session()
    assert s.dev_ingest_per_record(b"\xf0\x00\xf7") is False


def test_dev_ingest_per_record_rejects_a_reply_for_a_different_record():
    factory = Dump.from_file(str(FACTORY))
    song0 = next(f for f in factory.frames if f.type == 2 and f.rec_num == 0)
    s = _loaded_session()
    assert s.dev_ingest_per_record(song0.to_bytes(), 2, 1) is False
    assert s.dev_ingest_per_record(song0.to_bytes(), 2, 0) is True


def test_dev_load_overlays_onto_an_open_document():
    s = _loaded_session()
    before_songs = len([f for f in s.dump.frames if f.type == 2])
    preset = s._frames(1)[0]
    mutated = list(preset.values)
    mutated[0] = ord("Z")
    s.dev_load({1: [mutated]})
    assert s._frames(1)[0].values[0] == ord("Z")
    assert len([f for f in s.dump.frames if f.type == 2]) == before_songs
    assert s.dirty is True   # the document no longer matches the opened file


@pytest.mark.parametrize("path", ["bulk", "per_record"])
@pytest.mark.parametrize("edited, device_differs, expected", [
    (False, False, False), (False, True, True), (True, False, True), (True, True, True)])
def test_device_read_never_hides_unsaved_changes(path, edited, device_differs, expected):
    s = _loaded_session()
    song = s._frames(2)[0]
    values = list(song.values)
    if device_differs:
        values[0] ^= 1
    if edited:
        s.set(1, 5, 0, s.get(1, 5, 0) ^ 1)   # a record the read does not cover
    if path == "bulk":
        s.dev_load({2: [values]})
    else:
        reply = Dump.from_bytes(song.to_bytes()).frames[0]
        reply.values[:] = values
        assert s.dev_ingest_per_record(reply.to_bytes(), 2, song.rec_num)
    assert s.dirty is expected
    assert (s.save() != FACTORY.read_bytes()) is expected


@pytest.mark.parametrize("path", ["bulk", "per_record"])
def test_device_read_keeps_bytes_between_frames(path):
    """An overlay swaps frame objects; bytes preserved from the opened file must survive it."""
    raw = FACTORY.read_bytes()
    split = raw.index(0xF7) + 1
    data = raw[:split] + b"\x01\x02" + raw[split:]
    s = Session()
    s.load(data)
    first = s.dump.frames[0]
    if path == "bulk":
        assert (first.type, first.rec_num) == (1, 0)
        s.dev_load({1: [list(first.values)]})
    else:
        assert s.dev_ingest_per_record(first.to_bytes(), first.type, first.rec_num)
    assert s.dump.frames[0] is not first
    assert s.save() == data
