# PyInstaller spec for the packaged uploader. From the uploader folder:
#     pyinstaller --noconfirm packaging/abook-uploader.spec
# It writes dist/abook-uploader; packaging/assemble.py then adds the tools and licenses.
from pathlib import Path

root = Path(SPECPATH).parent

a = Analysis([str(root / "desktop.py")], pathex=[str(root)], datas=[(str(root / "assets"), "assets")])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, exclude_binaries=True, name="abook-uploader", console=False,
          icon=str(root / "assets" / "logo-mark.png"))
coll = COLLECT(exe, a.binaries, a.datas, name="abook-uploader")
