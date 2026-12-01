"""Build an unsigned x64 MSIX for the Microsoft Store from the PyInstaller one-folder build.

    .venv\\Scripts\\pyinstaller packaging\\keept.spec --noconfirm --distpath dist --workpath build
    .venv\\Scripts\\python tools\\build_msix.py [--dist dist\\KeepT] [--out dist\\msix] [--sdk-bin DIR]

The Store signs the package, so the output is unsigned. MakeAppx.exe and MakePri.exe come
from the Windows SDK or the Microsoft.Windows.SDK.BuildTools NuGet package; pass --sdk-bin or
put them on PATH. The package version is keept.__version__ with a fourth part of 0 (the Store
reserves it).
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

IDENTITY_NAME = "KettenKI.KeepT"
PUBLISHER = "CN=4DBE467B-3CC6-4FD7-86D5-4874AC316E7D"
PUBLISHER_DISPLAY_NAME = "KettenKI"
DISPLAY_NAME = "KeepT"
DESCRIPTION = "Translate the text on your screen with one key, right where it is. Offline and private."
LANGUAGES = ("en-US", "de-DE", "es-ES", "fr-FR", "it-IT", "pt-PT", "nl-NL", "pl-PL")  # UI languages
MIN_WINDOWS = "10.0.19041.0"  # Windows 10 2004: SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)
MAX_TESTED = "10.0.26100.0"

# (file stem, width, height) at scale 100; every scale below is generated.
TILES = (("Square44x44Logo", 44, 44), ("Square71x71Logo", 71, 71), ("Square150x150Logo", 150, 150),
         ("Wide310x150Logo", 310, 150), ("Square310x310Logo", 310, 310), ("StoreLogo", 50, 50))
SCALES = (100, 125, 150, 200, 400)
TARGET_SIZES = (16, 20, 24, 30, 32, 36, 40, 48, 60, 64, 72, 80, 96, 256)  # taskbar, Start, Explorer


def package_version() -> str:
    text = (ROOT / "keept" / "__init__.py").read_text(encoding="utf-8")
    version = re.search(r'__version__ = "(\d+)\.(\d+)\.(\d+)"', text)
    if not version:
        raise SystemExit("keept/__init__.py: __version__ must be X.Y.Z")
    return ".".join(version.groups()) + ".0"


def manifest(version: str) -> str:
    langs = "\n".join(f'    <Resource Language="{lang}" />' for lang in LANGUAGES)
    from keept.platform.msix import STARTUP_TASK_ID

    return f"""<?xml version="1.0" encoding="utf-8"?>
<Package
  xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
  xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10"
  xmlns:desktop="http://schemas.microsoft.com/appx/manifest/desktop/windows10"
  xmlns:rescap="http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities"
  IgnorableNamespaces="uap desktop rescap">
  <Identity Name="{IDENTITY_NAME}" Publisher="{PUBLISHER}" Version="{version}" ProcessorArchitecture="x64" />
  <Properties>
    <DisplayName>{DISPLAY_NAME}</DisplayName>
    <PublisherDisplayName>{PUBLISHER_DISPLAY_NAME}</PublisherDisplayName>
    <Logo>Assets\\StoreLogo.png</Logo>
    <Description>{escape(DESCRIPTION)}</Description>
  </Properties>
  <Dependencies>
    <TargetDeviceFamily Name="Windows.Desktop" MinVersion="{MIN_WINDOWS}" MaxVersionTested="{MAX_TESTED}" />
  </Dependencies>
  <Resources>
{langs}
  </Resources>
  <Applications>
    <Application Id="KeepT" Executable="KeepT.exe" EntryPoint="Windows.FullTrustApplication">
      <uap:VisualElements DisplayName="{DISPLAY_NAME}" Description="{escape(DESCRIPTION)}"
        BackgroundColor="transparent" Square150x150Logo="Assets\\Square150x150Logo.png"
        Square44x44Logo="Assets\\Square44x44Logo.png">
        <uap:DefaultTile Wide310x150Logo="Assets\\Wide310x150Logo.png" Square71x71Logo="Assets\\Square71x71Logo.png"
          Square310x310Logo="Assets\\Square310x310Logo.png" ShortName="{DISPLAY_NAME}" />
      </uap:VisualElements>
      <Extensions>
        <desktop:Extension Category="windows.startupTask" Executable="KeepT.exe" EntryPoint="Windows.FullTrustApplication">
          <desktop:StartupTask TaskId="{STARTUP_TASK_ID}" Enabled="true" DisplayName="{DISPLAY_NAME}" />
        </desktop:Extension>
      </Extensions>
    </Application>
  </Applications>
  <Capabilities>
    <Capability Name="internetClient" />
    <rescap:Capability Name="runFullTrust" />
  </Capabilities>
</Package>
"""


def render_assets(out: Path) -> None:
    """Tiles and logos from keept/icon.py: the icon centred on a transparent canvas."""
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QGuiApplication, QImage, QPainter

    from keept.icon import render_icon

    _app = QGuiApplication.instance() or QGuiApplication(["build_msix"])
    out.mkdir(parents=True, exist_ok=True)

    def save(name: str, w: int, h: int, fill: float) -> None:
        canvas = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.transparent)
        side = max(8, round(min(w, h) * fill))
        p = QPainter(canvas)
        p.drawImage(QRectF((w - side) / 2, (h - side) / 2, side, side), render_icon(side))
        p.end()
        if not canvas.save(str(out / name)):
            raise SystemExit(f"could not write {name}")

    for stem, w, h in TILES:
        # Small logos fill their box; tiles keep a margin like other Start menu icons.
        fill = 1.0 if stem in ("Square44x44Logo", "StoreLogo") else 0.6
        for scale in SCALES:
            save(f"{stem}.scale-{scale}.png", round(w * scale / 100), round(h * scale / 100), fill)
    for size in TARGET_SIZES:
        for suffix in ("", "_altform-unplated", "_altform-lightunplated"):
            save(f"Square44x44Logo.targetsize-{size}{suffix}.png", size, size, 1.0)


def find_tool(name: str, sdk_bin: str | None) -> str:
    candidates = [Path(sdk_bin) / name] if sdk_bin else []
    candidates += [Path(p) for p in sorted(glob.glob(
        rf"{os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')}\Windows Kits\10\bin\10.*\x64\{name}"),
        reverse=True)]
    for c in candidates:
        if c.is_file():
            return str(c)
    found = shutil.which(name)
    if found:
        return found
    raise SystemExit(f"{name} not found: install the Windows SDK or pass --sdk-bin")


def build(dist: Path, out_dir: Path, sdk_bin: str | None) -> Path:
    if not (dist / "KeepT.exe").is_file():
        raise SystemExit(f"{dist}\\KeepT.exe not found: run PyInstaller first")
    version = package_version()
    stage = ROOT / "build" / "msix" / "root"
    if stage.exists():
        shutil.rmtree(stage)
    shutil.copytree(dist, stage)
    render_assets(stage / "Assets")
    (stage / "AppxManifest.xml").write_text(manifest(version), encoding="utf-8")

    makepri, makeappx = find_tool("makepri.exe", sdk_bin), find_tool("makeappx.exe", sdk_bin)
    pri_config = ROOT / "build" / "msix" / "priconfig.xml"
    subprocess.run([makepri, "createconfig", "/cf", str(pri_config), "/dq", "_".join(LANGUAGES),
                    "/pv", "10.0.0", "/o"], check=True, stdout=subprocess.DEVNULL)
    subprocess.run([makepri, "new", "/pr", str(stage), "/cf", str(pri_config), "/mn", str(stage / "AppxManifest.xml"),
                    "/of", str(stage / "resources.pri"), "/o"], check=True, stdout=subprocess.DEVNULL)

    out_dir.mkdir(parents=True, exist_ok=True)
    package = out_dir / f"KeepT-{version}-x64.msix"
    subprocess.run([makeappx, "pack", "/d", str(stage), "/p", str(package), "/o"], check=True,
                   stdout=subprocess.DEVNULL)
    print(f"{package} ({package.stat().st_size / 1e6:.0f} MB, version {version}, unsigned)")
    return package


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dist", default=str(ROOT / "dist" / "KeepT"), help="PyInstaller one-folder output")
    ap.add_argument("--out", default=str(ROOT / "dist" / "msix"), help="folder for the .msix")
    ap.add_argument("--sdk-bin", help="folder with makeappx.exe and makepri.exe")
    args = ap.parse_args()
    build(Path(args.dist), Path(args.out), args.sdk_bin)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
