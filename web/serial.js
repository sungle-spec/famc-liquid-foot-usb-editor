"use strict";
// WebSerial device layer for the LF+ (Chrome/Edge over https or localhost).
//
// Pyodide can't block on async serial I/O, so the byte-level protocol stays in Python
// (lfeditor.comms.protocol via webapi: dev_handshake/dev_read_command/dev_load/…) and THIS file
// does only the async navigator.serial orchestration: open the port, write request frames, drain
// the streamed reply, slice it per FOOT_READ_CMDS, and hand the decoded records back to Python.
//
// HARDWARE-VERIFIED 2026-07-13 (LF+ over FTDI USB-serial, Chrome/macOS): connect, full pull
// (byte-identical to a desktop-path pull of the same device), per-record write + ACK + readback,
// and clean disconnect. Reads are non-destructive; writes are gated behind an explicit confirm.

const SERIAL_BAUD = 230400;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const u8 = (pyBytes) => { const a = pyBytes.toJs(); pyBytes.destroy && pyBytes.destroy(); return a instanceof Uint8Array ? a : new Uint8Array(a); };

class WebSerialLink {
  constructor(port) { this.port = port; this.reader = null; this.chunks = []; this._run = false; this._pending = new Uint8Array(0); }
  async open(baud) {
    await this.port.open({ baudRate: baud });
    try { await this.port.setSignals({ dataTerminalReady: true, requestToSend: true }); } catch (_e) { /* not all backends support signals */ }
    await sleep(300);
    this._run = true; this._readLoop();
  }
  async _readLoop() {
    try {
      this.reader = this.port.readable.getReader();
      while (this._run) {
        const { value, done } = await this.reader.read();
        if (done) break;
        if (value && value.length) this.chunks.push(value);
      }
    } catch (_e) { /* cancelled on close */ }
    finally { try { this.reader && this.reader.releaseLock(); } catch (_e) {} }
  }
  async write(bytes) {
    const w = this.port.writable.getWriter();
    try { await w.write(bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes)); }
    finally { w.releaseLock(); }
  }
  _takePending() {
    const pending = this._pending;
    this._pending = new Uint8Array(0);
    return pending;
  }
  _concat(parts) {
    const total = parts.reduce((n, c) => n + c.length, 0);
    const res = new Uint8Array(total); let o = 0;
    for (const c of parts) { res.set(c, o); o += c.length; }
    return res;
  }
  // collect bytes until `idleMs` passes with none arriving (or `overallMs` total)
  async drain(idleMs, overallMs) {
    const start = Date.now(); let last = Date.now(); const out = [];
    const pending = this._takePending();
    if (pending.length) { out.push(pending); last = Date.now(); }
    while (Date.now() - start < overallMs) {
      if (this.chunks.length) { while (this.chunks.length) out.push(this.chunks.shift()); last = Date.now(); }
      else if (out.length && Date.now() - last > idleMs) break;
      await sleep(10);
    }
    return this._concat(out);
  }
  // Read until one complete F0..F7 frame that `accept` takes has arrived, returning IMMEDIATELY —
  // no idle wait. Mirrors lfeditor/comms/transport.py::SerialTransport.read_one_frame: for a reply
  // that's always exactly one bounded frame (the per-record read path), `drain`'s idle wait
  // pays a fixed cost on *every* request just to reconfirm silence the frame's own F7
  // terminator already implied. Bytes after the frame stay in `_pending` for the next read.
  // Frames `accept` turns down (a stale ACK, a reply that arrived after its own request timed out)
  // are dropped and the wait goes on: handing one back would leave the real reply queued for the
  // next request, putting every later read out of step.
  async drainOneFrame(overallMs, accept = () => true) {
    const start = Date.now();
    let buf = this._takePending();
    while (Date.now() - start < overallMs) {
      if (this.chunks.length) {
        buf = this._concat([buf, ...this.chunks.splice(0)]);
      }
      let e;
      while ((e = buf.indexOf(0xF7)) !== -1) {
        const s = buf.lastIndexOf(0xF0, e); // the last F0: skips a frame cut off before its F7
        const frame = s === -1 ? null : buf.slice(s, e + 1);
        buf = buf.slice(e + 1);
        if (frame && accept(frame)) {
          this._pending = buf;
          return frame;
        }
      }
      await sleep(10);
    }
    this._pending = buf;
    return new Uint8Array(0);
  }
  async close() {
    this._run = false;
    try { this.reader && await this.reader.cancel(); } catch (_e) {}
    try { await this.port.close(); } catch (_e) {}
  }
}

function hasEditorHandshake(reply) {
  // Desktop connect() requires F0 05 00 7C … — a stale ACK (F0 09 F7) is not a session.
  if (!reply || reply.length < 7) return false;
  for (let i = 0; i + 6 < reply.length; i++) {
    if (reply[i] === 0xF0 && reply[i + 1] === 0x05 && reply[i + 2] === 0x00 && reply[i + 3] === 0x7C) {
      const end = reply.indexOf(0xF7, i + 1);
      if (end !== -1 && end - i + 1 >= 7) return true;
    }
  }
  return false;
}

const Device = {
  link: null,
  supported() { return "serial" in navigator; },

  async connect() {
    if (!this.supported()) { deviceMsg("WebSerial needs Chrome/Edge over https (or localhost)."); return false; }
    let port;
    try { port = await navigator.serial.requestPort(); } catch (_e) { deviceMsg("No port selected."); return false; }
    this.link = new WebSerialLink(port);
    try { await this.link.open(SERIAL_BAUD); } catch (e) { deviceMsg("Could not open the port: " + e); this.link = null; return false; }
    // handshake into Editor Mode (retry — the device sometimes drops the first after a session)
    const hs = u8(App.session.dev_handshake());
    let reply = new Uint8Array();
    for (let i = 0; i < 6; i++) {
      await this.link.write(hs);
      reply = await this.link.drain(400, 1200);
      if (hasEditorHandshake(reply)) break;
      await sleep(1500);
    }
    if (!hasEditorHandshake(reply)) { deviceMsg("No reply — is the LF+ connected and powered?"); await this.link.close(); this.link = null; return false; }
    await this.link.write(u8(App.session.dev_session())); // CA session-begin (no reply)
    await this.link.drain(300, 600);
    onDeviceConnected(true);
    deviceMsg("Connected — device in Editor Mode.");
    return true;
  },

  async pull() {
    if (!this.link) return;
    deviceMsg("Reading from LF+…");
    const cmds = App.session.dev_read_cmds().toJs(); // [[x, rtype, rlen], …]
    const recordsByType = {};
    for (const [x, rtype, rlen] of cmds) {
      await this.link.write(u8(App.session.dev_read_command(x)));
      let data = await this.link.drain(1000, 12000);
      if (!data.length) continue;
      if (data.length % rlen === 1) data = data.slice(0, -1); // drop trailing status byte
      if (data.length % rlen) {
        deviceMsg(`Malformed bulk reply for type ${rtype}: ${data.length} bytes is not a multiple of ${rlen}.`);
        return;
      }
      const n = data.length / rlen;
      const lists = [];
      for (let i = 0; i < n; i++) lists.push(Array.from(data.slice(i * rlen, (i + 1) * rlen)));
      if (lists.length) recordsByType[rtype] = lists;
    }
    const pyObj = App.pyodide.toPy(recordsByType);
    const counts = App.session.dev_load(pyObj); pyObj.destroy();
    counts.destroy();

    // Song/Setlist/IASwitch: the 2013-editor-style PER-RECORD path (one request per record, one
    // genuine .syx frame back — confirmed on hardware 2026-07-15). Song and Setlist normally
    // come back over their bulk commands above (0x08/0x09, found 2026-07-16 disassembling the
    // original v6.31 editor — see lfeditor/comms/protocol.py FOOT_READ_CMDS), so this loop is a
    // FALLBACK: it skips any per-record type `recordsByType` already has (mirrors pull_dump()'s
    // Python fallback logic) and only runs for the rest. Each per-record reply is a single bounded frame, so drainOneFrame
    // returns the instant it sees the F7 terminator — no idle wait (see
    // WebSerialLink.drainOneFrame; found 2026-07-16 chasing a "hangs on reading device" report).
    // MAX_CONSECUTIVE_MISSES mirrors lfeditor/comms/protocol.py: a device that has stopped
    // answering ENTIRELY for a type (wrong firmware, wedged link) must not burn the full 3s
    // timeout on every remaining slot. A real hit resets the streak, so sparse-but-populated
    // data (not every slot need be used) isn't cut short by scattered gaps.
    const MAX_CONSECUTIVE_MISSES = 30;
    const PER_RECORD_TYPE_NAMES = { 2: "Song", 3: "IASwitch", 5: "Setlist" };
    const perRecordCmds = App.session.dev_per_record_cmds().toJs()   // [[cmd, rtype, count], …]
      .filter(([, rtype]) => !recordsByType[rtype]);
    for (const [cmd, rtype, count] of perRecordCmds) {
      const tname = PER_RECORD_TYPE_NAMES[rtype] || `type${rtype}`;
      let misses = 0;
      for (let recNum = 0; recNum < count; recNum++) {
        await this.link.write(u8(App.session.dev_per_record_command(cmd, recNum)));
        const data = await this.link.drainOneFrame(3000,
          (frame) => App.session.dev_ingest_per_record(frame, rtype, recNum));
        if (data.length) { misses = 0; }
        else if (++misses >= MAX_CONSECUTIVE_MISSES) break;
        if ((recNum + 1) % 25 === 0 || recNum + 1 === count) {
          deviceMsg(`Reading ${tname}… (${recNum + 1}/${count})`);
        }
      }
    }

    const finalCounts = App.pyodide.runPython("session.counts()").toJs();
    onDeviceRead("LF+ device read", finalCounts);
    deviceMsg("Read complete.");
  },

  async writeCurrent(type_, idx) {
    if (!this.link) { deviceMsg("Not connected."); return; }
    const frame = u8(App.session.dev_write_frame(type_, idx));
    if (!frame.length) { deviceMsg("Nothing to write."); return; }
    await this.link.write(frame);
    const ack = await this.link.drain(600, 3000);
    // device ACK is F0 09 F7
    const ok = ack.length >= 3 && (() => { for (let i = 0; i + 2 < ack.length + 1; i++) if (ack[i] === 0xF0 && ack[i + 1] === 0x09 && ack[i + 2] === 0xF7) return true; return false; })();
    deviceMsg(ok ? "Write acknowledged by device." : "No ACK — write may not have landed.");
  },

  async disconnect() {
    if (this.link) {
      try { await this.link.write(u8(App.session.dev_exit())); await sleep(200); } catch (_e) {}
      await this.link.close(); this.link = null;
    }
    onDeviceConnected(false);
    deviceMsg("Disconnected.");
  },
};
