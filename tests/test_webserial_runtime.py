"""Exercise browser serial coordination in Node without a device."""

import pathlib
import shutil
import subprocess

import pytest


def test_frame_filter_preserves_trailing_bytes_and_operations_are_exclusive():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for browser-runtime checks")
    serial = pathlib.Path(__file__).resolve().parents[1] / "web" / "serial.js"
    script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('node:assert/strict');
vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8'));
const messages = [];
global.deviceMsg = message => messages.push(message);
(async () => {
  const link = new WebSerialLink({});
  link.chunks.push(Uint8Array.of(0xF0, 0x09, 0xF7, 0xF0, 0x16));
  link.chunks.push(Uint8Array.of(0xF7, 0xF0, 0x17, 0xF7));
  assert.deepEqual(await link.drainOneFrame(50, raw => raw[1] === 0x16), Uint8Array.of(0xF0, 0x16, 0xF7));
  assert.deepEqual(await link.drainOneFrame(50), Uint8Array.of(0xF0, 0x17, 0xF7));

  let release;
  const pending = Device.run(() => new Promise(resolve => { release = resolve; }));
  assert.equal(await Device.disconnect(), false);
  assert.match(messages.at(-1), /current device operation/);
  release(true);
  assert.equal(await pending, true);
  assert.equal(await Device.run(() => { throw Error('device removed'); }), false);
  assert.equal(messages.at(-1), 'device removed');
  assert.equal(await Device.run(() => 42), 42);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run([node, "-e", script, str(serial)], check=True, capture_output=True, text=True)
