# Building & releasing the LF+ Editor

The editor is pure Python + PySide6, so it runs on macOS, Windows and Linux from the same source
tree — **no fork, no platform branch of the code**. This repo is the **source** repo: run it with
`python -m lfeditor` and test it with the commands below.

**Packaging and the OS builds live in a separate repo:**
[famc-liquid-foot-editor-builds](https://github.com/sungle-spec/famc-liquid-foot-editor-builds).
It holds the PyInstaller spec, the icon generator, the Linux AppImage tooling, and the 3-OS
build/release workflow — and it hosts the **Releases** users download.

## Producing bundles

In the builds repo: **Actions → build → Run workflow**, with

- `ref` — the source ref to build. The default is `main`. For a release, use the full tested
  commit SHA so every OS job and the release job resolve the same source.
- `release_tag` — optional. Set it to the editor version at that ref with a `v` prefix to publish
  the editor and firmware-loader bundles for all three OSes plus `SHA256SUMS.txt`. Leave it
  empty to get run artifacts.

Each OS runner checks out this repo, overlays `packaging/`, and runs both frozen binaries'
`--selftest` before packaging. The editor test builds the window headless and loads a factory
file. The loader test checks firmware metadata and write gates offline.

The builds repo checks this repo out anonymously (both are public) — no token setup needed.

## Testing the source

[tests.yml](../.github/workflows/tests.yml) runs headless pytest on Ubuntu, Windows and macOS with
Python 3.12 and Node.js 24 on pushes to `main`, pull requests and manual runs. Node runs the
browser-runtime regression tests. The Linux job also checks JavaScript syntax, builds the
Pyodide ZIP and checks its integrity. For local tests, use a virtual environment and put Node on
`PATH`.

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q -rs --timeout=180 --timeout-method=thread
python -m lfeditor --selftest
python -m lffirmware --selftest
```

Pytest and the editor self-test default to headless Qt. A public checkout skips cases that
depend on private captures or backups. For the browser smoke test, see [WEB.md](WEB.md#local-development).

## Cutting a release

1. Bump `lfeditor/__init__.py::__version__` here and merge to `main`.
2. Wait for source tests on all OSes, then record the full commit SHA (`git rev-parse HEAD`).
3. Run the builds-repo workflow with `ref: <that full SHA>` and `release_tag: vX.Y.Z`.

The release tag is created in the builds repository. It does not replace the source SHA supplied
as `ref`; retain that SHA with the release/build record.

The release job re-verifies tag == version, generates one combined `SHA256SUMS.txt`, and attaches
everything to a GitHub Release on the builds repo. Users verify with `sha256sum -c SHA256SUMS.txt`
(macOS: `shasum -a 256 -c`).

## Building locally

From a clean source checkout with the virtual environment active, clone the builds repo as a
sibling and copy its packaging files into the source checkout. Run these commands in Bash
(Git Bash on Windows). Build on the target OS because PyInstaller can't cross-compile.

```bash
git clone https://github.com/sungle-spec/famc-liquid-foot-editor-builds ../famc-liquid-foot-editor-builds
mkdir -p packaging
cp -R ../famc-liquid-foot-editor-builds/packaging/. packaging/
python -m pip install -r requirements-dev.txt pillow
QT_QPA_PLATFORM=offscreen python packaging/make_icons.py
python -m PyInstaller --noconfirm packaging/lfeditor.spec
python -m PyInstaller --noconfirm packaging/lffirmware.spec
./dist/LFFirmwareLoader/LFFirmwareLoader --selftest
./dist/LFPlusEditor/LFPlusEditor --selftest   # Windows: dist\LFPlusEditor\LFPlusEditor.exe
```

On Windows use the corresponding `.exe` files under `dist`. On Linux build the editor AppImage
with `bash packaging/linux/make_appimage.sh`.
The overlaid `packaging/` directory is git-ignored here.

## Runtime notes for users

* **Windows** — the Liquid Foot+ needs the **FTDI VCP driver** for the USB-serial port to appear
  (most systems already have it via Windows Update). The app is unsigned, so SmartScreen shows
  *"Windows protected your PC"* → **More info → Run anyway**.
* **Linux** — serial ports (`/dev/ttyUSB*`) require membership in the `dialout` group:
  `sudo usermod -aG dialout $USER` then log out/in. Make the AppImage executable
  (`chmod +x *.AppImage`) and run it.
* **macOS** — the downloads are for Apple silicon and are unnotarized. If macOS blocks the
  first launch, follow the [macOS steps in Getting Started](GETTING_STARTED.md#macos).

## Deferred: code signing

Not wired up yet (it needs your certificates):

* **macOS** — `codesign --deep --options runtime` with a Developer ID, then `notarytool submit`
  + `stapler staple`. Add the cert (`.p12`) and an app-specific password as builds-repo secrets
  and a signing step before the `ditto` zip.
* **Windows** — Authenticode-sign `LFPlusEditor.exe` with `signtool` using an EV/OV code-signing
  cert. Add the cert + password as secrets and a signing step before `Compress-Archive`.

Until then, the runtime notes above tell users how to get past the OS warnings.
