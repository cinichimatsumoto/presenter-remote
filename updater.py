"""Checks GitHub Releases for a newer version, downloads it and swaps it in (packaged app only)."""
import hashlib, json, os, platform, re, shutil, subprocess, sys, tempfile, urllib.request, zipfile
from pathlib import Path
from version import VERSION

FROZEN = getattr(sys, "frozen", False)


def repo():
    """'owner/name' of the GitHub repository. The release build writes it into repo.txt."""
    if os.environ.get("PRESENTER_REPO"):
        return os.environ["PRESENTER_REPO"].strip()
    p = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "repo.txt"
    return p.read_text().strip() if p.exists() else ""


def platform_tag():
    s, m = platform.system(), platform.machine().lower()
    if s == "Windows":
        return "windows-x64"
    if s == "Darwin":
        return "macos-arm64" if m in ("arm64", "aarch64") else "macos-x64"
    return ""


def vtuple(v):
    return tuple(int(x) for x in (re.findall(r"\d+", str(v).split("-")[0]) + ["0", "0", "0"])[:3])


def ssl_context():
    """The computer's own trusted certificates plus certifi's list. The packaged app and some Pythons (for example python.org builds on a Mac)
    have no system certificates, and company proxies or antivirus tools add their own, so both are needed."""
    import ssl
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass
    return ctx


def _get(url, timeout=20):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "presenter-remote", "Accept": "application/vnd.github+json"}), timeout=timeout, context=ssl_context())


def check():
    """Ask GitHub for the latest release. Never raises."""
    out = {"current": VERSION, "available": False}
    r = repo()
    if not r:
        return {**out, "error": "No update source is configured."}
    try:
        d = json.load(_get(f"https://api.github.com/repos/{r}/releases/latest"))
    except Exception as e:
        return {**out, "error": f"Couldn’t reach GitHub: {e}"}
    name = f"PresenterRemote-{platform_tag()}.zip"
    assets = {a["name"]: a["browser_download_url"] for a in d.get("assets", [])}
    latest = str(d.get("tag_name", "")).lstrip("v")
    return {**out, "latest": latest, "notes": d.get("body") or "", "page": d.get("html_url", ""), "url": assets.get(name), "sha_url": assets.get(name + ".sha256"),
            "available": name in assets and vtuple(latest) > vtuple(VERSION)}


def download(info, data):
    """Download, verify and unpack the new version into <data>/update/new."""
    if not info.get("url") or not info.get("sha_url"):
        raise RuntimeError("This release is missing its download or checksum file.")
    dest = Path(data) / "update"
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    zp = dest / "update.zip"
    with _get(info["url"], 300) as r, open(zp, "wb") as f:
        shutil.copyfileobj(r, f)
    want = _get(info["sha_url"]).read().decode().split()[0].lower()
    if hashlib.sha256(zp.read_bytes()).hexdigest() != want:
        shutil.rmtree(dest, ignore_errors=True)
        raise RuntimeError("The download didn’t match its checksum and was discarded.")
    out = dest / "new"
    if platform.system() == "Darwin":
        subprocess.run(["ditto", "-x", "-k", str(zp), str(out)], check=True)  # keeps permissions and links
    else:
        zipfile.ZipFile(zp).extractall(out)
    zp.unlink()
    (dest / "version.txt").write_text(info["latest"])


def staged(data):
    """Version of a downloaded update that is waiting to be installed, or None."""
    d = Path(data) / "update"
    try:
        v = (d / "version.txt").read_text().strip()
        if vtuple(v) > vtuple(VERSION) and (d / "new").exists():
            return v
    except OSError:
        pass
    shutil.rmtree(d, ignore_errors=True)
    return None


def apply(data):
    """Start a helper that replaces this app after it quits, then relaunches it. The caller must exit right after."""
    if not FROZEN:
        raise RuntimeError("Automatic updates are only available in the packaged app. Download the latest release from GitHub.")
    upd, pid, tmp = Path(data) / "update", os.getpid(), Path(tempfile.gettempdir())
    if platform.system() == "Windows":
        target, new = Path(sys.executable).parent, upd / "new" / "PresenterRemote"
        if not os.access(target, os.W_OK):
            raise PermissionError(f"Presenter Remote can’t write to {target}. Move the app to a folder you own.")
        bat = tmp / "presenter-remote-update.bat"
        bat.write_text(f'''@echo off
:wait
tasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul
if not errorlevel 1 (
  timeout /t 1 /nobreak >nul
  goto wait
)
taskkill /F /IM PresenterRemote.exe >nul 2>&1
robocopy "{new}" "{target}" /E /R:30 /W:1 /NFL /NDL /NJH /NJS >nul
start "" "{target}\\PresenterRemote.exe"
rmdir /s /q "{upd}"
''')
        subprocess.Popen(["cmd", "/c", str(bat)], creationflags=0x08000200, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif platform.system() == "Darwin":
        target, new = Path(sys.executable).resolve().parents[2], upd / "new" / "PresenterRemote.app"
        if not os.access(target.parent, os.W_OK):
            raise PermissionError(f"Presenter Remote can’t write to {target.parent}. Move the app to Applications or a folder you own.")
        sh = tmp / "presenter-remote-update.sh"
        sh.write_text(f'''#!/bin/bash
while kill -0 {pid} 2>/dev/null; do sleep 0.5; done
pkill -f "{target}/Contents/MacOS" 2>/dev/null
rm -rf "{target}.old"
if mv "{target}" "{target}.old"; then
  if mv "{new}" "{target}"; then rm -rf "{target}.old"; else mv "{target}.old" "{target}"; fi
fi
xattr -cr "{target}" 2>/dev/null
rm -rf "{upd}"
open "{target}"
''')
        subprocess.Popen(["/bin/bash", str(sh)], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        raise RuntimeError("Automatic updates are available on Windows and macOS only.")
