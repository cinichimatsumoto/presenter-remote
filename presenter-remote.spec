# Build with:  pyinstaller presenter-remote.spec --noconfirm
import os, sys
sys.path.insert(0, os.getcwd())
from PyInstaller.utils.hooks import collect_submodules, collect_data_files
from version import VERSION

hidden = ["certifi"] + collect_submodules("pynput") + collect_submodules("pystray") + collect_submodules("zeroconf")
if sys.platform != "win32":  # Windows shows the settings in an Edge/Chrome app window, so it needs no webview or .NET
    hidden += collect_submodules("webview")
if sys.platform == "win32":
    hidden += collect_submodules("winsdk") + ["comtypes", "pycaw", "psutil"]
if sys.platform == "darwin":
    hidden += ["AppKit", "Foundation", "Quartz", "WebKit", "objc", "ApplicationServices"]

datas = [("web", "web"), ("config.default.json", ".")] + collect_data_files("certifi")
if os.path.exists("repo.txt"):
    datas.append(("repo.txt", "."))
icon = next((f for f in ("icon.ico" if sys.platform == "win32" else "icon.icns",) if os.path.exists(f)), None)

a = Analysis(["host.py"], datas=datas, hiddenimports=hidden, excludes=["tkinter"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="PresenterRemote", console=False, icon=icon)
coll = COLLECT(exe, a.binaries, a.datas, name="PresenterRemote")
if sys.platform == "darwin":
    app = BUNDLE(coll, name="PresenterRemote.app", icon=icon, bundle_identifier="com.presenterremote.app",
                 info_plist={"CFBundleName": "Presenter Remote", "CFBundleShortVersionString": VERSION, "LSUIElement": True,
                             "NSHighResolutionCapable": True,
                             "NSAppleEventsUsageDescription": "Presenter Remote reads what Spotify or Music is playing."})
