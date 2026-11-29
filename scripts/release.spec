# PyInstaller spec for the standalone Lumi macOS app.
import importlib.metadata
import os
import runpy
import sysconfig
from pathlib import Path

project = Path(SPECPATH).parent
version = runpy.run_path(str(project / "lightbar_proximity/__init__.py"))["__version__"]
notary_profile = os.environ.get("LIGHTBAR_NOTARY_PROFILE") or None
identity = (os.environ.get("LIGHTBAR_SIGN_IDENTITY") or None) if notary_profile else None
arch = os.environ.get("LIGHTBAR_TARGET_ARCH") or None

_REQUIRED_THIRD_PARTY_PACKAGES = (
    "mijiaAPI",
    "pycryptodome",
    "Pillow",
    "qrcode",
    "requests",
    "certifi",
    "charset-normalizer",
    "idna",
    "urllib3",
    "tzlocal",
    "pyinstaller",
    "pyobjc-core",
    "pyobjc-framework-Cocoa",
)
_OPTIONAL_THIRD_PARTY_PACKAGES = (
    "pyobjc-framework-ServiceManagement",
)


def _collect_dist_license_files(name: str, *, optional: bool = False) -> list[tuple[str, str]]:
    try:
        distribution = importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        if optional:
            return []
        raise
    collected: list[tuple[str, str]] = []
    for file in distribution.files or ():
        if ".dist-info/" in file.as_posix() and file.name.lower().startswith(
            ("license", "copying", "notice")
        ):
            parts = file.parts[1:-1]
            destination = Path("ThirdPartyLicenses") / name
            if parts:
                destination = destination.joinpath(*parts)
            collected.append((str(distribution.locate_file(file)), str(destination)))
    return collected


license_files: list[tuple[str, str]] = []
for name in _REQUIRED_THIRD_PARTY_PACKAGES:
    entries = _collect_dist_license_files(name, optional=False)
    if name == "pyobjc-core" and not entries:
        # pyobjc-core 13.x omits LICENSE.txt from .dist-info/; share upstream PyObjC MIT license from pyobjc-framework-Cocoa
        cocoa_entries = _collect_dist_license_files("pyobjc-framework-Cocoa", optional=True)
        for src_path, _ in cocoa_entries:
            entries.append((src_path, "ThirdPartyLicenses/pyobjc-core/licenses"))
    license_files.extend(entries)

for name in _OPTIONAL_THIRD_PARTY_PACKAGES:
    license_files.extend(_collect_dist_license_files(name, optional=True))

python_license = Path(sysconfig.get_path("stdlib")) / "LICENSE.txt"
if python_license.is_file():
    license_files.append((str(python_license), "ThirdPartyLicenses/Python"))

root_notice = project / "NOTICE"
if not root_notice.is_file():
    raise FileNotFoundError(f"Missing root NOTICE file: {root_notice}")
license_files.append((str(root_notice), "ThirdPartyLicenses"))

bleunlock_license = project / "ThirdPartyLicenses/BLEUnlock/LICENSE"
if not bleunlock_license.is_file():
    raise FileNotFoundError(f"Missing required third-party license: {bleunlock_license}")
license_files.append((str(bleunlock_license), "ThirdPartyLicenses/BLEUnlock"))

wireless_notice = project / "ThirdPartyLicenses/WirelessProtocols/NOTICE.md"
if not wireless_notice.is_file():
    raise FileNotFoundError(f"Missing wireless protocol notice: {wireless_notice}")
license_files.append((str(wireless_notice), "ThirdPartyLicenses/WirelessProtocols"))

native_dylib = project / "lightbar_proximity/_native/liblumi_ble.dylib"
if not native_dylib.is_file():
    raise FileNotFoundError(
        f"Missing compiled native BLE library: {native_dylib} (run scripts/build_native.sh first)"
    )

a = Analysis(
    [str(project / "scripts/app_entry.py")],
    pathex=[str(project)],
    binaries=[(str(native_dylib), "lightbar_proximity/_native")],
    datas=license_files
    + [
        (str(project / "lightbar_proximity/ui" / pattern), "lightbar_proximity/ui")
        for pattern in ("*.html", "*.css", "*.js", "*.png")
    ],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="lumi",
    console=False,
    target_arch=arch,
    codesign_identity=identity,
)
dist = COLLECT(exe, a.binaries, a.datas, name="lumi")
app = BUNDLE(
    dist,
    name="Lumi.app",
    icon=str(project / "assets/AppIcon.icns"),
    bundle_identifier="io.github.lumi-lightbar.app",
    codesign_identity=identity,
    version=version,
    info_plist={
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": "Lumi",
        "CFBundleName": "Lumi",
        "CFBundleVersion": version,
        "LSMinimumSystemVersion": "13.0",
        "LSUIElement": True,
        "LSApplicationCategoryType": "public.app-category.utilities",
        "NSLocalNetworkUsageDescription": (
            "Lumi needs local network access to discover and control your "
            "Xiaomi / Mijia / Yeelight / Redmi desk lights."
        ),
        "NSBluetoothAlwaysUsageDescription": (
            "Lumi uses Bluetooth Low Energy to detect your phone or watch proximity "
            "for desk lighting, display wake, auto-lock, and auto-unlock."
        ),
        "NSHumanReadableCopyright": (
            "Copyright © 2026 Lumi Contributors (GPL-3.0-or-later). "
            "Includes BLEUnlock components Copyright © 2019-2022 Takeshi Sone (MIT)."
        ),
    },
)
