"""Execute renderer listener lifecycle in Node with a minimal DOM."""
import json
import pathlib
import shutil
import subprocess

import pytest

from lfeditor.schema import schema_json


def test_navigation_releases_dependent_enum_listeners():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for renderer runtime regression")
    renderer = pathlib.Path(__file__).resolve().parents[1] / "web" / "render.js"
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.isConnected = true; }
  appendChild(child) { this.children.push(child); }
  set innerHTML(_) { this.children = []; }
}
global.document = { createElement: tag => new Element(tag) };
const listeners = new Set();
global.window = {
  addEventListener(type, fn, options) {
    listeners.add(fn);
    options?.signal.addEventListener('abort', () => listeners.delete(fn), { once: true });
  },
  removeEventListener(type, fn) { listeners.delete(fn); }
};
vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8'));
let device = 0;
const app = { get(t, i, off) { return off === 0 ? device : 7; } };
const field = { kind: 'enum', offset: 1, depends_on: 0, options_by: {0: {7: 'First'}, 1: {7: 'Second'}} };
const tab = { kind: 'record', type: 3, columns: [[{title: 'Sync', fields: [field]}]] };
const root = new Element('root');
for (let i = 0; i < 50; i++) {
  root.innerHTML = '';
  LFRender.renderTab(app, tab, i, root);
  assert.equal(listeners.size, 1);
}
const select = root.children[0].children[0].children[0].children[1].children[0];
assert.equal(select.children[0].textContent, 'First');
device = 1;
for (const fn of listeners) fn({detail: {t: 3, i: 49, off: 0}});
assert.equal(select.children[0].textContent, 'Second');
root.innerHTML = '';
LFRender.renderTab(app, {...tab, columns: []}, 0, root);
assert.equal(listeners.size, 0);
'''
    subprocess.run([node, "-e", script, str(renderer)], check=True, capture_output=True, text=True)


def test_plus_one_int_fields_use_the_display_range():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for renderer runtime regression")
    renderer = pathlib.Path(__file__).resolve().parents[1] / "web" / "render.js"
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.isConnected = true; }
  appendChild(child) { this.children.push(child); }
  set innerHTML(_) { this.children = []; }
}
global.document = { createElement: tag => new Element(tag) };
global.window = { addEventListener() {}, removeEventListener() {} };
vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8'));
const app = { get() { return 15; }, set() {} };
const field = { kind: 'int', offset: 49, lo: 0, hi: 15, plus_one: true };
const tab = { kind: 'record', type: 4, columns: [[{title: 'MIDI', fields: [field]}]] };
const root = new Element('root');
LFRender.renderTab(app, tab, 0, root);
function findInput(node) {
  if (node.tag === 'input') return node;
  for (const child of node.children || []) {
    const hit = findInput(child);
    if (hit) return hit;
  }
  return null;
}
const inp = findInput(root);
assert.equal(inp.min, 1);
assert.equal(inp.max, 16);
assert.equal(inp.value, 16);
'''
    subprocess.run([node, "-e", script, str(renderer)], check=True, capture_output=True, text=True)


def test_web_handshake_rejects_a_stale_ack():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for renderer runtime regression")
    serial = pathlib.Path(__file__).resolve().parents[1] / "web" / "serial.js"
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
global.navigator = {};
global.App = {};
vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8'));
assert.equal(hasEditorHandshake(Uint8Array.from([0xF0, 0x09, 0xF7])), false);
assert.equal(hasEditorHandshake(Uint8Array.from([0xF0, 0x05, 0x00, 0x7C, 0x00, 0x00, 0xF7])), true);
'''
    subprocess.run([node, "-e", script, str(serial)], check=True, capture_output=True, text=True)


def _run_serial_js(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for renderer runtime regression")
    web = pathlib.Path(__file__).resolve().parents[1] / "web"
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true });
global.App = {}; global.deviceMsg = () => {}; global.onDeviceRead = () => {};
vm.runInThisContext(fs.readFileSync(process.argv[1] + '/serial.js', 'utf8')
  + ';globalThis.Link = WebSerialLink; globalThis.Dev = Device;');
const reply = (n) => Uint8Array.from([0xF0, 0x22, n, 0xF7]);
const ACK = Uint8Array.from([0xF0, 0x09, 0xF7]);
(async () => {
''' + body + r'''
})().catch((e) => { console.error(e); process.exit(1); });
'''
    result = subprocess.run([node, "-e", script, str(web)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_web_per_record_read_survives_a_stray_reply():
    '''One stale ACK, one late reply and one unanswered slot must cost at most that slot.'''
    _run_serial_js(r'''
const link = new Link({}), received = [], wanted = [];
link.chunks.push(ACK);
link.drain = async () => new Uint8Array(0);           // no bulk answers: forces the fallback
const wait = link.drainOneFrame.bind(link);
link.drainOneFrame = (ms, accept) => wait(60, accept);
link.write = async (bytes) => {
  if (bytes[0] !== 1) return;                         // only per-record requests are answered
  const n = bytes[1];
  if (n === 3) return;                                // unanswered in time...
  if (n === 4) link.chunks.push(reply(3));            // ...its reply turns up late
  link.chunks.push(reply(n));
};
const py = (a) => ({ toJs: () => a, destroy() {} });
App.session = {
  dev_read_cmds: () => py([[5, 1, 168]]), dev_read_command: () => py(Uint8Array.from([0])),
  dev_load: () => py(null), dev_per_record_cmds: () => py([[0x0B, 2, 10]]),
  dev_per_record_command: (cmd, n) => py(Uint8Array.from([1, n])),
  dev_ingest_per_record(frame, rtype, n) {
    if (frame[1] !== 0x22 || frame[2] !== n) return false;
    received.push(n); return true;
  },
};
App.pyodide = { toPy: () => py(null), runPython: () => py({}) };
Dev.link = link;
await Dev.pull();
assert.deepEqual(received, [0, 1, 2, 4, 5, 6, 7, 8, 9]);
''')


def test_web_frame_reader_handles_buffered_split_and_cut_off_frames():
    _run_serial_js(r'''
const link = new Link({}), buffer = link.chunks;
link.chunks.push(Uint8Array.from([...reply(1), ...reply(2), 0xF0, 0x22]));
assert.deepEqual(await link.drainOneFrame(100), reply(1));
const start = Date.now();
assert.deepEqual(await link.drainOneFrame(2000), reply(2));   // already buffered: no new data needed
assert.ok(Date.now() - start < 1000);
assert.equal((await link.drainOneFrame(30)).length, 0);       // half a frame is not a reply
link.chunks.push(Uint8Array.from([3, 0xF7]));
assert.deepEqual(await link.drainOneFrame(100), reply(3));    // ...and is completed later
link.chunks.push(Uint8Array.from([0xF0, 0x22, ...reply(4)]));
assert.deepEqual(await link.drainOneFrame(100), reply(4));    // a cut-off frame costs only itself
assert.equal(link.chunks, buffer);                            // livecal.js holds this same array
''')


@pytest.mark.parametrize("loaded, badge, session, expected", [
    (False, False, True, False), (True, False, False, False),
    (True, True, False, True), (True, False, True, True)])
def test_web_unsaved_badge_after_a_device_read(loaded, badge, session, expected):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for renderer runtime regression")
    source = (pathlib.Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(encoding="utf-8")
    start = source.index("function onDeviceRead")
    body = source[start:source.index("\n}", start) + 2]
    js = lambda b: "true" if b else "false"  # noqa: E731
    script = f'''
const assert = require('assert');
global.document = {{ getElementById: () => ({{}}) }};
for (const f of ['buildTabStrip', 'selectTab', 'refreshToolbarState', 'setStatus']) global[f] = () => {{}};
global.App = {{ loaded: {js(loaded)}, dirty: {js(badge)}, session: {{ dirty: {js(session)} }},
  schema: {{ tab_order: ['x'] }}, markDirty(d) {{ this.dirty = d; }} }};
{body}
onDeviceRead('read', {{}});
assert.equal(App.dirty, {js(expected)});
assert.equal(App.session.dirty, {js(expected)});
assert.equal(App.loaded, true);
'''
    subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)


def test_pages_map_fallback_and_page_nicknames_relabel_the_board_and_pickers():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for renderer runtime regression")
    renderer = pathlib.Path(__file__).resolve().parents[1] / "web" / "render.js"
    tab = next(t for t in json.loads(schema_json())["tabs"] if t["kind"] == "pages")
    script = r'''
const fs = require("fs"), vm = require("vm"), assert = require("node:assert/strict");
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.classList = { toggle() {} };
  }
  appendChild(child) { this.children.push(child); }
  append(...children) { this.children.push(...children); }
  set innerHTML(_) { this.children = []; }
  get options() { return this.children; }
  querySelectorAll(selector) {
    const classes = selector.slice(1).split(".");
    return this.children.flatMap(child => {
      const match = classes.every(c => (child.className || "").split(" ").includes(c));
      return [...(match ? [child] : []), ...child.querySelectorAll(selector)];
    });
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
}
global.document = { createElement: tag => new Element(tag) };
global.window = new EventTarget();
vm.runInThisContext(fs.readFileSync(process.argv[1], "utf8"));
const tab = JSON.parse(process.argv[2]);
const bytes = {
  [tab.func1_off]: 128,
  [tab.func2_off]: 202,
  [tab.params.force_ia_map_off]: 2,
};
let nick = "SOLO";
const app = {
  displayMap: "preset",
  count: () => 1,
  pageNames: () => ["", "", nick],
  rawNames: () => ["", "", "Full name"],
  get: (t, i, off) => bytes[off] || 0,
  set: (t, i, off, value) => { bytes[off] = value; },
  displayMapOptions: () => [["auto", "Auto", true], ["preset", "Preset", false], ["none", "No map", true]],
  displayNames: (choice, force) => [choice === "auto" && force === 2 ? "FUZZ" : "DIRECT"],
};
const root = new Element("root");
LFRender.renderTab(app, tab, 0, root);
const selectedTile = root.querySelectorAll(".switchtile").find(tile => tile.dataset.btn === 0);
const functionValues = i => root.querySelectorAll(".funcpick")[i].children[1];
const mapPicker = root.querySelector(".displaymap");
assert.equal(mapPicker.value, "auto");
assert.equal(selectedTile.querySelector(".tilefn.f1").textContent, "(001) FUZZ");
assert.equal(functionValues(0).options[0].textContent, "(001) FUZZ");
assert.equal(selectedTile.querySelector(".tilefn.f2").textContent, "(003) SOLO");
assert.equal(functionValues(1).options[2].textContent, "(003) SOLO");
assert.equal(functionValues(1).value, "3");
assert.equal(functionValues(1).options.length, 50);

mapPicker.value = "none";
mapPicker.onchange();
assert.equal(selectedTile.querySelector(".tilefn.f1").textContent, "(001) DIRECT");
assert.equal(functionValues(0).value, "1");
nick = "LEAD";
window.dispatchEvent(new Event("lf-page-name"));
assert.equal(selectedTile.querySelector(".tilefn.f2").textContent, "(003) LEAD");
assert.equal(functionValues(1).options[2].textContent, "(003) LEAD");
assert.equal(bytes[tab.func1_off], 128);
assert.equal(bytes[tab.func2_off], 202);
'''
    run = subprocess.run([node, "-e", script, str(renderer), json.dumps(tab)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
