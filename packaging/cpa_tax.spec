# PyInstaller spec for the download-and-run desktop app.
# Build: uv run --group build pyinstaller packaging/cpa_tax.spec --noconfirm
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).parent
ICONS = ROOT / "build" / "icons"
NAME = "CPA Tax Platform"

datas = collect_data_files("cpa_tax") + collect_data_files("fpdf")
hiddenimports = (collect_submodules("uvicorn") + collect_submodules("cpa_tax")
                 + ["multipart", "python_multipart", "sqlalchemy.dialects.sqlite"])

a = Analysis(
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT / "src")],
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "pytest", "psycopg", "psycopg_binary"],
    noarchive=False,
)
pyz = PYZ(a.pure)
icon = str(ICONS / ("icon.icns" if sys.platform == "darwin" else "icon.ico"))

exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name=NAME if sys.platform != "linux" else "cpa-tax-platform",
    console=False if sys.platform in ("darwin", "win32") else True,
    icon=icon if sys.platform != "linux" else None,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name=NAME if sys.platform != "linux" else "cpa-tax-platform", upx=False)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name=f"{NAME}.app",
        icon=icon,
        bundle_identifier="com.cpataxplatform.desktop",
        version="0.1.0",
        info_plist={
            "CFBundleDisplayName": NAME,
            "CFBundleShortVersionString": "0.1.0",
            "LSMinimumSystemVersion": "12.0",
            "NSHighResolutionCapable": True,
        },
    )
