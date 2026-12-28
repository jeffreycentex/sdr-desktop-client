# SPDX-License-Identifier: GPL-3.0-or-later
# PyInstaller spec:  pyinstaller --noconfirm sdrclient.spec
# Produces self-contained GUI + CLI executables with the native digital decoder
# AND (when installed in the build environment) bundled SoapySDR + SDR driver
# modules (RTL-SDR, HackRF, Airspy, etc.) inside soapy-modules/.

import os
import runpy
import sys

from PyInstaller.utils.hooks import collect_submodules

decoder_name = "sdr-data-decoder.exe" if sys.platform == "win32" else "sdr-data-decoder"
decoder = os.path.join(SPECPATH, "build", "decoder", decoder_name)
if not os.path.isfile(decoder):
    raise SystemExit("Run 'python build_decoder.py' before building the application")

licenses = os.path.join(SPECPATH, "third_party", "fldigi-core")

hidden = collect_submodules("sdrclient")
binaries = [(decoder, "decoder")]

for optional in ("samplerate", "av"):
    try:
        __import__(optional)
        hidden.append(optional)
    except ImportError:
        print("NOTE: optional package %r not installed; build will lack it" % optional)

# Bundle SoapySDR + installed hardware driver plugins (e.g. SoapyRTLSDR, HackRF, Airspy)
try:
    import SoapySDR
    hidden.extend(["SoapySDR", "_SoapySDR"])
    modules = list(SoapySDR.listModules())
    for mod in modules:
        if os.path.isfile(mod):
            binaries.append((mod, "soapy-modules"))
            print("Bundling SoapySDR module:", mod)
    if not modules:
        print("NOTE: SoapySDR is installed, but no driver modules were found in SoapySDR.listModules()")
except Exception as e:
    print("NOTE: SoapySDR not installed in build environment (%s); build will rely on system SoapySDR" % e)

datas = [
    (os.path.join(SPECPATH, "LICENSE"), "licenses"),
    (os.path.join(licenses, "COPYING"), "licenses/fldigi-core"),
    (os.path.join(licenses, "COPYING.LESSER"), "licenses/fldigi-core"),
    (os.path.join(licenses, "THIRD_PARTY_NOTICES.md"), "licenses/fldigi-core"),
    (os.path.join(licenses, "README.md"), "licenses/fldigi-core"),
    (os.path.join(licenses, "vendor", "fldigi", "AUTHORS"), "licenses/fldigi-core"),
    (os.path.join(licenses, "vendor", "fldigi", "SOURCE.json"), "licenses/fldigi-core"),
    (os.path.join(licenses, "web", "licenses", "*"), "licenses/tiniconv"),
]

a = Analysis(
    ["run_sdrclient.py"],
    pathex=["."],
    hiddenimports=hidden,
    binaries=binaries,
    datas=datas,
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)
assets = os.path.join(SPECPATH, "assets")
version = runpy.run_path(os.path.join(SPECPATH, "sdrclient", "__init__.py"))["__version__"]

if sys.platform == "darwin":
    gui = EXE(pyz, a.scripts, [], exclude_binaries=True, name="SDR Desktop Client",
              console=False, upx=False)
    cli = EXE(pyz, a.scripts, [], exclude_binaries=True, name="sdrclient-cli",
              console=True, upx=False)
    coll = COLLECT(gui, cli, a.binaries, a.datas, name="SDR Desktop Client", upx=False)
    icon = os.path.join(assets, "kiwiremote.icns")
    app = BUNDLE(
        coll,
        name="SDR Desktop Client.app",
        bundle_identifier="net.sdrclient.app",
        version=version,
        icon=icon if os.path.isfile(icon) else None,
        info_plist={
            "CFBundleVersion": version,
            "LSBackgroundOnly": False,
            "NSHighResolutionCapable": True,
            "NSMicrophoneUsageDescription": (
                "SDR Desktop Client captures audio from microphones, line-in, "
                "and virtual loopback devices (e.g. BlackHole) for digital decoding and recording."
            ),
        },
    )
else:
    icon = os.path.join(assets, "kiwiremote.ico") if sys.platform == "win32" else None
    if icon and not os.path.isfile(icon):
        icon = None
    gui = EXE(pyz, a.scripts, a.binaries, a.datas, name="SDR Desktop Client",
              console=False, upx=False, icon=icon)
    cli = EXE(pyz, a.scripts, a.binaries, a.datas, name="sdrclient-cli",
              console=True, upx=False)
