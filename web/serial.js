"use strict";
// WebSerial device layer for the LF+ (Chrome/Edge over https or localhost).
//
// Pyodide can't block on async serial I/O, so the byte-level protocol stays in Python
// (lfeditor.comms.protocol via webapi: dev_handshake/dev_read_command/dev_begin_pull/…) and THIS file
// does only the async navigator.serial orchestration: open the port, write request frames, drain
// the streamed replies, and hand them to Python for validation and decoding.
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
    this._run = true; this._readerTask = this._readLoop();
  }
  async _readLoop() {
    try {
      this.reader = this.port.readable.getReader();
      while (this._run) {
        const { value, done } = await this.reader.read();
        if (done) {
          if (this._run) this._readError = new Error("Serial input closed.");
          break;
        }
        if (value && value.length) this.chunks.push(value);
      }
    } catch (e) { if (this._run) this._readError = e; }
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
      if (this._readError) throw this._readError;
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
      if (this._readError) throw this._readError;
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
    await this._readerTask;
    try { await this.port.close(); } catch (_e) {}
  }
}

function fromPy(value) {
  try { return value.toJs(); }
  finally { value.destroy(); }
}

const Device = {
  link: null,
  busy: false,
  live: false,
  supported() { return "serial" in navigator; },

  async run(operation, { live = false } = {}) {
    if (this.busy || (this.live && !live)) {
      deviceMsg("Finish the current device operation first.");
      return false;
    }
    this.busy = true;
    try { return await operation(); }
    catch (e) { deviceMsg(e.message || String(e)); return false; }
    finally { this.busy = false; }
  },

  connect() {
    return this.run(async () => {
      if (this.link) return true;
      if (!this.supported()) { deviceMsg("WebSerial needs Chrome/Edge over https (or localhost)."); return false; }
      let port;
      try { port = await navigator.serial.requestPort(); }
      catch (_e) { deviceMsg("No port selected."); return false; }
      const link = new WebSerialLink(port);
      try {
        await link.open(SERIAL_BAUD);
        const hs = u8(App.session.dev_handshake());
        let ready = false;
        for (let i = 0; i < 6; i++) {
          await link.write(hs);
          const reply = await link.drain(400, 1200);
          if (App.session.dev_valid_handshake(reply)) { ready = true; break; }
          if (i < 5) await sleep(1500);
        }
        if (!ready) throw new Error("No LF+ handshake. Check that the controller is connected and powered.");
        await link.write(u8(App.session.dev_session())); // CA session-begin
        await link.drain(300, 600);
      } catch (e) {
        await link.close();
        throw e;
      }
      this.link = link;
      onDeviceConnected(true);
      deviceMsg("Connected — device in Editor Mode.");
      return true;
    });
  },

  pull() {
    return this.run(async () => {
      if (!this.link) { deviceMsg("Not connected."); return; }
      deviceMsg("Reading from LF+…");
      const pull = App.session.dev_begin_pull();
      try {
        const bulkTypes = new Set();
        for (const [cmd, type, length] of fromPy(App.session.dev_read_cmds())) {
          await this.link.write(u8(App.session.dev_read_command(cmd)));
          const data = await this.link.drain(1000, 12000);
          if (pull.ingest_bulk(type, length, data)) bulkTypes.add(type);
        }

        // The per-record path fills in types for which the bulk command returned no records.
        const maxMisses = 30;
        const names = { 2: "Song", 3: "IA Slot", 5: "Setlist" };
        for (const [cmd, type, count] of fromPy(App.session.dev_per_record_cmds())) {
          if (bulkTypes.has(type)) continue;
          let misses = 0;
          for (let number = 0; number < count; number++) {
            await this.link.write(u8(App.session.dev_per_record_command(cmd, number)));
            const reply = await this.link.drainOneFrame(3000, raw => pull.ingest_record(type, number, raw));
            if (reply.length) misses = 0;
            else if (++misses >= maxMisses) break;
            if ((number + 1) % 25 === 0 || number + 1 === count) {
              deviceMsg(`Reading ${names[type] || `type ${type}`}… (${number + 1}/${count})`);
            }
          }
        }

        const counts = fromPy(pull.finish());
        onDocumentLoaded("LF+ device read", counts, App.dirty || App.session.dirty);
      } finally {
        pull.destroy();
      }
    });
  },

  writeCurrent(type, index) {
    return this.run(async () => {
      if (!this.link) { deviceMsg("Not connected."); return; }
      const frame = u8(App.session.dev_write_frame(type, index));
      if (!frame.length) { deviceMsg("Nothing to write."); return; }
      await this.link.write(frame);
      const ack = await this.link.drain(600, 3000);
      deviceMsg(hasDeviceAck(ack) ? "Write acknowledged by device." : "No ACK — write may not have landed.");
    });
  },

  disconnect() {
    return this.run(async () => {
      if (this.link) {
        try { await this.link.write(u8(App.session.dev_exit())); await sleep(200); } catch (_e) {}
        await this.link.close();
        this.link = null;
      }
      onDeviceConnected(false);
      deviceMsg("Disconnected.");
    });
  },
};

function hasDeviceAck(bytes) {
  for (let i = 0; i + 2 < bytes.length; i++) {
    if (bytes[i] === 0xF0 && bytes[i + 1] === 0x09 && bytes[i + 2] === 0xF7) return true;
  }
  return false;
}
