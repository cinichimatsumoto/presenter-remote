#!/usr/bin/env python3
"""Presenter Remote host: serves the phone app and the host settings page, and turns phone actions into keys and mouse moves."""
import asyncio, hashlib, io, json, os, platform, secrets, shutil, socket, subprocess, sys, threading, time, webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse
from pathlib import Path
import aiohttp
from aiohttp import web, WSMsgType
from pynput.keyboard import Controller as Keyboard, Key
from pynput.mouse import Controller as Mouse, Button

import obs
import updater
from version import VERSION

HERE = Path(__file__).parent
OS = platform.system()
FROZEN = getattr(sys, "frozen", False)  # running as the packaged app
BASE = Path(getattr(sys, "_MEIPASS", HERE))  # bundled files (web pages, default config)


def data_dir():  # settings, sounds and log live here, so updates never touch them
    if not FROZEN:
        return HERE
    root = {"Windows": Path(os.environ.get("APPDATA", Path.home())), "Darwin": Path.home() / "Library" / "Application Support"}.get(OS, Path.home() / ".local" / "share")
    d = root / "PresenterRemote"
    d.mkdir(parents=True, exist_ok=True)
    return d


DATA = data_dir()
CFG = DATA / "config.json"
kb, mouse = Keyboard(), Mouse()
LASTERR = {}
CLIENTS, LOCKS, SEEN = {}, {}, {}  # SEEN: app key -> name as the system shows it
OWN = {"presenterremote", "presenter remote", "python", "pythonw"}
BUILTIN = ("present", "general", "media", "mouse", "keyboard", "sounds")
CATEGORIES = {"mouse": "Basic input", "keyboard": "Basic input", "present": "Presentation", "media": "Media", "sounds": "Media"}  # remotes that always exist
SOUNDS = DATA / "sounds"
AUDIO = {".mp3", ".wav"}
CTYPES = {"audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/wave": ".wav"}
MAXSND = 50 * 1024 * 1024

NAMED = {n: getattr(Key, n) for n in "ctrl alt shift cmd enter esc space tab backspace delete home end page_up page_down left right up down".split()}
NAMED.update({f"f{i}": getattr(Key, f"f{i}") for i in range(1, 13)})
NAMED.update({"win": Key.cmd, "command": Key.cmd, "option": Key.alt, "control": Key.ctrl, "escape": Key.esc,
              "return": Key.enter, "pageup": Key.page_up, "pagedown": Key.page_down})
MEDIA = {"playpause": Key.media_play_pause, "next": Key.media_next, "prev": Key.media_previous,
         "volup": Key.media_volume_up, "voldown": Key.media_volume_down, "mute": Key.media_volume_mute}

# ---------- config ----------
_cfg = (0, None)


def save(cfg):
    global _cfg
    CFG.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    _cfg = (CFG.stat().st_mtime, cfg)


def builtin_remotes(buttons):
    def r(rid, name, controls, fav, glob=False):
        return {"id": rid, "name": name, "match": [], "keys": {}, "fav": fav, "global": glob, "controls": controls}
    return [r("present", "Present", [{"type": "slides"}], True), r("general", "General", buttons, False, True),
            r("media", "Media", [{"type": "media"}], True), r("mouse", "Mouse", [{"type": "touchpad"}], True),
            r("keyboard", "Keyboard", [{"type": "keybar"}], False), r("sounds", "Sounds", [{"type": "sounds"}], False)]


def templates():
    """Starter remotes for common apps, using each app's default shortcuts on this computer's system."""
    mac = OS == "Darwin"
    mod = "cmd" if mac else "ctrl"
    b = lambda label, keys: {"type": "button", "label": label, "keys": keys}
    slides, media = {"type": "slides"}, {"type": "media"}

    def t(tid, name, match, controls, keys=None):
        return {"id": tid, "name": name, "match": match, "keys": keys or {}, "fav": False, "global": True, "controls": controls}
    show = {"next": "right", "prev": "left"}
    out = [t("powerpoint", "PowerPoint", ["powerpnt", "microsoft powerpoint"],
             [slides, b("From start", "cmd+shift+enter" if mac else "f5"), b("From this slide", "cmd+enter" if mac else "shift+f5"),
              b("Black screen", "b"), b("White screen", "w"), b("End show", "esc")] + ([] if mac else [b("Laser pointer", "ctrl+l")]), show),
           t("vlc", "VLC", ["vlc"],
             [b("Play / Pause", "space"), b("Full screen", "cmd+f" if mac else "f"), b("Back 10 s", "cmd+ctrl+left" if mac else "alt+left"),
              b("Forward 10 s", "cmd+ctrl+right" if mac else "alt+right"), b("Volume up", mod + "+up"), b("Volume down", mod + "+down"), b("Mute", "m")]),
           t("spotify", "Spotify", ["spotify"],
             [media, b("Shuffle", "alt+s" if mac else "ctrl+s"), b("Repeat", "alt+r" if mac else "ctrl+r"), b("Like", "alt+shift+b"), b("Search", mod + "+k")]),
           t("obs", "OBS Studio", ["obs", "obs64"], [{"type": "obs"}])]
    if mac:
        out.insert(1, t("keynote", "Keynote", ["keynote"], [slides, b("Play slideshow", "cmd+alt+p"), b("Black screen", "b"), b("White screen", "w"), b("End show", "esc")], show))
    return out


def add_keyboard(cfg):
    """Keyboard used to be part of the Mouse remote; give it its own."""
    at = next((n for n, r in enumerate(cfg["remotes"]) if r["id"] == "mouse"), len(cfg["remotes"]) - 1)
    mouse = cfg["remotes"][at] if cfg["remotes"] else None
    if mouse and [c["type"] for c in mouse["controls"]] == ["touchpad", "keybar"]:
        mouse["controls"] = [{"type": "touchpad"}]
    cfg["remotes"].insert(at + 1, {"id": "keyboard", "name": "Keyboard", "match": [], "keys": {}, "fav": False, "global": False,
                                   "controls": [{"type": "keybar"}]})
    for hidden in [cfg.get("hide_default", []), *[d.get("hide", []) for d in cfg.get("devices", {}).values()]]:
        if "mouse" in hidden:
            hidden.append("keyboard")


def to_remotes(cfg):
    """Profiles, Pad buttons and tabs become remotes."""
    if "default" not in cfg:  # the oldest layout
        cfg["default"] = {"keys": cfg.get("keys", {}), "pad": cfg.pop("pad", [])}
        cfg["apps"] = {k: {"keys": v} for k, v in cfg.get("apps", {}).items()}
    old, buttons = cfg.pop("default"), lambda pad: [{"type": "button", **b} for b in pad]
    cfg["keys"] = old.get("keys", {})
    remotes = builtin_remotes(buttons(old.get("pad", [])))
    for k, p in cfg.pop("apps", {}).items():
        remotes.append({"id": "app-" + secrets.token_hex(3), "name": p.get("name") or k, "match": [k], "keys": p.get("keys", {}),
                        "fav": False, "global": True, "controls": buttons(p.get("pad", old.get("pad", [])))})
    cfg["remotes"] = remotes
    every = ["present", "pad", "media", "mouse", "sounds"]

    def hidden(tabs):
        out = [x for x in ("present", "media", "mouse", "sounds") if x not in tabs] + ([] if "mouse" in tabs else ["keyboard"])
        return out + ([] if "pad" in tabs else ["general"] + [r["id"] for r in remotes[len(BUILTIN):]])
    cfg["hide_default"] = hidden(cfg.pop("tabs", every))
    for dv in cfg.get("devices", {}).values():
        dv["hide"] = hidden(dv.pop("tabs", every))


def load():
    global _cfg
    if not CFG.exists():
        shutil.copy(BASE / "config.default.json", CFG)
    if _cfg[1] is not None and CFG.stat().st_mtime == _cfg[0]:
        return _cfg[1]
    cfg = json.loads(CFG.read_text(encoding="utf-8"))
    changed = False
    if "remotes" not in cfg:  # convert settings from earlier versions, keeping a copy
        shutil.copy(CFG, CFG.with_name("config.backup.json"))
        to_remotes(cfg)
        changed = True
    cfg.setdefault("keys", {})
    cfg.setdefault("hide_default", [])
    cfg.setdefault("obs", {"port": 4455, "password": "", "screen": 2})
    if not any(r["id"] == "keyboard" for r in cfg["remotes"]):
        add_keyboard(cfg)
        changed = True
    cfg.setdefault("devices", {})
    cfg.setdefault("sounds", [])
    cfg.setdefault("global_pad", [])
    for k, v in (("host_id", secrets.token_hex(3)), ("require_approval", True), ("pin", "")):
        if k not in cfg:
            cfg[k] = v
            changed = True
    if not cfg.get("token"):
        cfg["token"] = secrets.token_urlsafe(12)
        changed = True
    if changed:
        save(cfg)
    else:
        _cfg = (CFG.stat().st_mtime, cfg)
    return cfg


def clean(d, old):
    keys = lambda k: {str(a): str(v).strip() for a, v in k.items() if str(v).strip()}
    safe_id = lambda s: "".join(c for c in str(s) if c.isalnum() or c in "-_")[:40]

    def button(b):
        k = next((k for k in ("keys", "text", "open", "action", "sound") if k in b), "keys")
        return {"label": str(b.get("label", "")).strip()[:40] or "Button", k: str(b.get(k, ""))}

    def control(c):
        kind = c.get("type")
        if kind == "button":
            return {"type": kind, **button(c)}
        if kind == "label":
            return {"type": kind, "text": str(c.get("text", ""))[:60]}
        return {"type": kind} if kind in ("slides", "media", "touchpad", "keybar", "sounds", "obs", "divider") else None

    remotes = {}
    for r in d.get("remotes", []):
        rid = safe_id(r.get("id", ""))
        if rid and rid not in remotes:
            match = [str(m).strip().lower().removesuffix(".exe") for m in r.get("match", [])]
            remotes[rid] = {"id": rid, "name": str(r.get("name", "")).strip()[:30] or "Remote", "match": list(dict.fromkeys(m for m in match if m)),
                            "keys": keys(r.get("keys", {})), "fav": bool(r.get("fav")), "global": bool(r.get("global")),
                            "controls": [x for x in map(control, r.get("controls", [])) if x]}
    for r in old["remotes"]:  # built-in remotes can't be deleted
        if r["id"] in BUILTIN:
            remotes.setdefault(r["id"], r)
    hide = lambda l: [i for i in map(safe_id, l) if i in remotes]
    snd = {s["id"]: s for s in old["sounds"]}
    pin = "".join(c for c in str(d.get("pin", "")) if c.isdigit())[:8]
    o = d.get("obs") or old.get("obs") or {}
    number = lambda v, fallback, top: int(v) if str(v).isdigit() and 0 < int(v) <= top else fallback
    return {"obs": {"port": number(o.get("port"), 4455, 65535), "password": str(o.get("password", ""))[:128], "screen": number(o.get("screen"), 2, 8)},
            "port": old["port"], "token": old["token"], "host_id": old["host_id"], "pin": pin if len(pin) >= 4 else "",
            "require_approval": bool(d.get("require_approval", old.get("require_approval", True))),
            "auto_update": bool(d.get("auto_update", old.get("auto_update", True))),
            "keys": keys(d.get("keys", {})), "remotes": list(remotes.values()), "hide_default": hide(d.get("hide_default", [])),
            "devices": {i: {**old["devices"][i], "name": str(v.get("name", "Phone"))[:30], "hide": hide(v.get("hide", []))}
                        for i, v in d.get("devices", {}).items() if i in old["devices"]},
            "sounds": [{**snd[s["id"]], "name": str(s.get("name", "Sound")).strip()[:40] or "Sound"} for s in d.get("sounds", []) if s.get("id") in snd],
            "global_pad": [button(b) for b in d.get("global_pad", []) if "action" not in b]}


# ---------- input ----------
_ax = (0.0, None)
AX_MSG = "Presenter Remote isn’t allowed to control this Mac yet. On your Mac, open Presenter Remote and follow the steps at the top of the settings window."
INPUT = {"move", "scroll", "click", "mdown", "mup", "type", "key", "btn", "gpad", "media"}


def ax_trusted(prompt=False):
    """macOS only: may this app press keys and move the mouse (Accessibility)? None on other systems or if unknown."""
    global _ax
    if OS != "Darwin":
        return None
    if not prompt and time.time() - _ax[0] < 3:
        return _ax[1]
    ok = None
    try:
        if prompt:
            from ApplicationServices import AXIsProcessTrustedWithOptions, kAXTrustedCheckOptionPrompt
            ok = bool(AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True}))
        else:
            import ctypes
            lib = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
            lib.AXIsProcessTrusted.restype = ctypes.c_bool
            ok = bool(lib.AXIsProcessTrusted())
    except Exception:
        pass
    _ax = (time.time(), ok)
    return ok


def press(combo):
    parts = [NAMED.get(p.strip().lower(), p.strip().lower()) for p in combo.split("+") if p.strip()]
    if not parts:
        return
    *mods, last = parts
    for m in mods:
        kb.press(m)
    try:
        kb.tap(last)
    finally:
        for m in reversed(mods):
            kb.release(m)


# ---------- switching to a locked app ----------
def win_windows():
    import ctypes, psutil
    from ctypes import wintypes
    u, out = ctypes.windll.user32, []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, _):
        if u.IsWindowVisible(h) and u.GetWindowTextLengthW(h) > 0:
            pid = wintypes.DWORD()
            u.GetWindowThreadProcessId(h, ctypes.byref(pid))
            try:
                n = psutil.Process(pid.value).name().lower()
            except Exception:
                n = ""
            out.append((h, n[:-4] if n.endswith(".exe") else n))
        return True
    u.EnumWindows(cb, 0)
    return out


def win_focus(app):
    import ctypes
    u = ctypes.windll.user32
    h = next((h for h, n in win_windows() if n == app), None)
    if h is None:
        return None
    prev = u.GetForegroundWindow() or 0
    if u.IsIconic(h):
        u.ShowWindow(h, 9)
    u.keybd_event(0x12, 0, 0, 0)  # a tap of Alt lets SetForegroundWindow through
    u.keybd_event(0x12, 0, 2, 0)
    u.SetForegroundWindow(h)
    return prev


def mac_focus(app):
    from AppKit import NSWorkspace
    ws = NSWorkspace.sharedWorkspace()
    target = next((a for a in ws.runningApplications() if str(a.localizedName() or "").lower() == app), None)
    if target is None:
        return None
    prev = ws.frontmostApplication()
    target.activateWithOptions_(2)
    for _ in range(8):
        time.sleep(0.05)
        f = ws.frontmostApplication()
        if f and str(f.localizedName() or "").lower() == app:
            return prev or True
    try:
        osa(f'tell application "{target.localizedName()}" to activate')
    except Exception:
        pass
    return prev or True


def run_in(app, fn, *args):
    """Bring `app` to the front, run fn, then return to the previous window."""
    global _cache
    prev = win_focus(app) if OS == "Windows" else mac_focus(app) if OS == "Darwin" else None
    if prev is None:
        raise RuntimeError(f"Couldn’t reach {app}. Make sure it’s open.")
    try:
        time.sleep(0.15)
        fn(*args)
        time.sleep(0.1)
    finally:
        _cache = (0.0, "")
        if OS == "Windows" and prev:
            import ctypes
            ctypes.windll.user32.SetForegroundWindow(prev)
        elif OS == "Darwin" and prev is not True:
            prev.activateWithOptions_(2)


_cache = (0.0, "")
_osa_off = 0.0


def mac_front():
    global _osa_off
    try:  # fast and needs no permission
        from AppKit import NSWorkspace
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return str(app.localizedName() or "") if app else ""
    except Exception:
        pass
    if time.time() < _osa_off:
        return ""
    try:
        return osa('tell application "System Events" to get name of first application process whose frontmost is true')
    except subprocess.TimeoutExpired:  # waiting for a permission prompt: try again later
        _osa_off = time.time() + 30
        return ""


def active():
    """Name of the app in front, lower case, without .exe (e.g. obs64 on Windows, obs on macOS)."""
    global _cache
    if time.time() - _cache[0] < 1:
        return _cache[1]
    name = ""
    try:
        if OS == "Windows":
            import ctypes, psutil
            u = ctypes.windll.user32
            pid = ctypes.c_ulong()
            u.GetWindowThreadProcessId(u.GetForegroundWindow(), ctypes.byref(pid))
            name = psutil.Process(pid.value).name()
        elif OS == "Darwin":
            name = mac_front()
    except Exception:
        pass
    raw = name[:-4] if name.lower().endswith(".exe") else name
    name = raw.lower()
    if name and name not in OWN:
        SEEN[name] = raw
    _cache = (time.time(), name)
    return name


_ft, _slow = None, 0.0


async def front():
    """The app in front, without ever making a phone wait long for it."""
    global _ft, _slow
    if time.time() - _cache[0] < 1:
        return _cache[1]
    if _ft is None or _ft.done():
        _ft = asyncio.ensure_future(asyncio.to_thread(active))
    elif time.time() < _slow:  # a lookup is stuck: use the last answer
        return _cache[1]
    try:
        return await asyncio.wait_for(asyncio.shield(_ft), 0.7)
    except asyncio.TimeoutError:
        _slow = time.time() + 10
        return _cache[1]


# ---------- what is playing, volume, seeking ----------
def osa(*lines):
    args = ["osascript"]
    for l in lines:
        args += ["-e", l]
    return subprocess.run(args, capture_output=True, text=True, timeout=2).stdout.strip()


async def win_session():
    from winsdk.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Mgr
    return (await Mgr.request_async()).get_current_session()


async def win_media():
    from winsdk.windows.media.control import GlobalSystemMediaTransportControlsSessionPlaybackStatus as PS
    s = await win_session()
    if s is None:
        return None
    props = await s.try_get_media_properties_async()
    playing = s.get_playback_info().playback_status == PS.PLAYING
    r = {"playing": playing, "title": props.title or "", "pos": 0, "dur": 0}
    try:
        tl = s.get_timeline_properties()
        r["dur"] = (tl.end_time - tl.start_time).total_seconds()
        r["pos"] = tl.position.total_seconds()
        if playing:
            r["pos"] += (datetime.now(timezone.utc) - tl.last_updated_time).total_seconds()
        r["pos"] = max(0, min(r["pos"], r["dur"]))
    except Exception:
        pass
    return r


_mac_app = None


_mac_retry = 0.0


def mac_media():
    global _mac_app, _mac_retry
    if time.time() < _mac_retry:
        return None
    best = None
    for app, div in (("Spotify", 1000), ("Music", 1)):
        try:
            out = osa(f'if application "{app}" is running then',
                      f'tell application "{app}" to return (player state as string) & "|" & (name of current track) & "|" & (player position as string) & "|" & (duration of current track as string)',
                      "end if")
        except subprocess.TimeoutExpired:  # waiting for a permission prompt: try again later
            _mac_retry = time.time() + 30
            return best
        try:
            state, rest = out.split("|", 1)
            title, pos, dur = rest.rsplit("|", 2)
            r = {"playing": state == "playing", "title": title, "pos": float(pos.replace(",", ".")), "dur": float(dur.replace(",", ".")) / div}
        except ValueError:
            continue
        if r["playing"]:
            _mac_app = app
            return r
        if best is None:
            best, _mac_app = r, app
    return best


def win_vol(set_to=None):
    import comtypes
    from ctypes import cast, POINTER
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    comtypes.CoInitialize()
    try:
        dev = AudioUtilities.GetSpeakers()
        ep = getattr(dev, "EndpointVolume", None) or cast(dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None), POINTER(IAudioEndpointVolume))
        if set_to is not None:
            ep.SetMasterVolumeLevelScalar(max(0, min(1, set_to / 100)), None)
            if set_to > 0:
                ep.SetMute(0, None)
        return {"v": round(ep.GetMasterVolumeLevelScalar() * 100), "m": bool(ep.GetMute())}
    finally:
        comtypes.CoUninitialize()


def mac_vol(set_to=None):
    if set_to is not None:
        osa(f"set volume output volume {max(0, min(100, int(set_to)))}")
        if set_to > 0:
            osa("set volume without output muted")
    v, m = osa("set s to get volume settings", 'return (output volume of s as string) & "|" & (output muted of s as string)').split("|")
    return {"v": int(v), "m": m == "true"}


STATE, BG, _want, _want_obs, _obs = {"media": None, "vol": None, "obs": None}, set(), 0.0, 0.0, None


def close_projector_sync():
    """OBS can't close a projector through its WebSocket, so close the window on this computer."""
    if OS == "Windows":
        import ctypes
        u, found = ctypes.windll.user32, False
        for handle, name in win_windows():
            if name in ("obs64", "obs"):
                title = ctypes.create_unicode_buffer(256)
                u.GetWindowTextW(handle, title, 256)
                if "projector" in title.value.lower():
                    u.PostMessageW(handle, 0x0010, 0, 0)  # WM_CLOSE
                    found = True
        if not found:
            raise RuntimeError("No OBS projector window was found. Close it with Esc on the computer.")
    elif OS == "Darwin":
        if ax_trusted() is False:
            raise RuntimeError(AX_MSG)
        run_in("obs", press, "esc")


def obs_panel():
    global _obs
    if _obs is None:
        _obs = obs.OBS(lambda: load()["obs"], lambda: asyncio.to_thread(close_projector_sync))
    return _obs


async def update_obs():
    STATE["obs"] = await obs_panel().state()


async def safe(c):
    try:
        return await c
    except Exception:
        return None


async def update_state():
    if OS == "Windows":
        media, vol = await safe(win_media()), await safe(asyncio.to_thread(win_vol))
    elif OS == "Darwin":
        media, vol = await safe(asyncio.to_thread(mac_media)), await safe(asyncio.to_thread(mac_vol))
    else:
        media = vol = None
    STATE.update(media=media, vol=vol)


async def poller(app):  # runs beside the server; only works while a phone has the Media tab open
    async def loop():
        while True:
            jobs = []
            if CLIENTS and time.time() - _want < 6 and not _vol["busy"]:
                jobs.append(update_state())
            if CLIENTS and time.time() - _want_obs < 6:
                jobs.append(update_obs())
            if jobs:
                await asyncio.gather(*jobs, return_exceptions=True)
            await asyncio.sleep(1.5)
    task = asyncio.create_task(loop())
    yield
    task.cancel()


_rf = None


def refresh_soon():  # one refresh shortly after the last change, however many changes there were
    global _rf
    if _rf and not _rf.done():
        _rf.cancel()

    async def go():
        await asyncio.sleep(0.5)
        await update_state()
    _rf = asyncio.ensure_future(go())


async def media_state():
    return STATE["media"], STATE["vol"]


def vol_apply(v):
    if OS == "Windows":
        win_vol(v)
    elif OS == "Darwin":
        osa(f"set volume output volume {v}", *(["set volume without output muted"] if v > 0 else []))


_vol = {"want": None, "busy": False}


async def vol_worker():
    _vol["busy"] = True
    try:
        while _vol["want"] is not None:
            v, _vol["want"] = _vol["want"], None
            try:
                await asyncio.to_thread(vol_apply, v)
                STATE["vol"] = {"v": v, "m": False}
            except Exception:
                pass
    finally:
        _vol["busy"] = False
    refresh_soon()


def vol_request(v):  # only the newest slider value matters, so the ones in between are skipped
    _vol["want"] = max(0, min(100, int(v)))
    if not _vol["busy"]:
        task = asyncio.ensure_future(vol_worker())
        BG.add(task)
        task.add_done_callback(BG.discard)


async def seek(pos):
    if OS == "Windows":
        s = await win_session()
        if s:
            await s.try_change_playback_position_async(int(pos * 10_000_000))
    elif OS == "Darwin" and _mac_app:
        await asyncio.to_thread(osa, f'tell application "{_mac_app}" to set player position to {pos}')


def open_target(t):
    t = t.strip()
    if t.startswith(("http://", "https://")):
        webbrowser.open(t)
    elif OS == "Windows":
        os.startfile(t)
    else:
        subprocess.Popen(["open" if OS == "Darwin" else "xdg-open", t])


# ---------- soundboard (plays on this computer) ----------
_procs, _alias, _n = [], [], 0
SND = ThreadPoolExecutor(max_workers=1)  # every playback call runs on this one thread


async def snd(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(SND, fn, *args)


def mci(cmd):  # Windows media control
    import ctypes
    buf = ctypes.create_unicode_buffer(64)
    return ctypes.windll.winmm.mciSendStringW(cmd, buf, 64, None), buf.value


def sfx_play(sid, cfg):
    global _n
    s = next((x for x in cfg["sounds"] if x["id"] == sid), None)
    if not s:
        return
    path = str(SOUNDS / s["file"])
    if OS == "Darwin":
        _procs[:] = [p for p in _procs if p.poll() is None]
        _procs.append(subprocess.Popen(["afplay", path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    elif OS == "Windows":
        for a in list(_alias):  # close sounds that have finished
            err, mode = mci(f"status {a} mode")
            if err or mode != "playing":
                mci(f"close {a}")
                _alias.remove(a)
        _n += 1
        a = f"snd{_n}"
        err, _ = mci(f'open "{path}" type {"mpegvideo" if path.lower().endswith(".mp3") else "waveaudio"} alias {a}')
        if err:
            raise RuntimeError("Windows couldn’t open this sound file.")
        _alias.append(a)
        mci(f"play {a}")
    else:
        raise RuntimeError("Sounds are supported on Windows and macOS only.")


def sfx_stop():
    for p in _procs:
        p.terminate()
    _procs.clear()
    if OS == "Windows":
        for a in _alias:
            mci(f"stop {a}")
            mci(f"close {a}")
        _alias.clear()


def add_sound(cfg, name, data, ext):
    sid = secrets.token_hex(4)
    SOUNDS.mkdir(exist_ok=True)
    (SOUNDS / f"{sid}{ext}").write_bytes(data)
    s = {"id": sid, "name": name.strip()[:40] or "Sound", "file": f"{sid}{ext}"}
    cfg["sounds"].append(s)
    save(cfg)
    return s


# ---------- phone side ----------
SW = {}  # per device: switch to the target app before sending keys


def lock_of(ws):
    return LOCKS.get(CLIENTS.get(ws))


async def target(ws):
    """The app a phone controls: the one it locked, or else the one in front."""
    l = lock_of(ws) if ws else None
    return l["app"] if l else await front()


def labels(buttons):
    return [b["label"] for b in buttons]


def remote_for(remotes, app):
    return next((r for r in remotes if app and app in r["match"]), None)


def public(c):  # what the phone needs to draw a control; keys stay on the computer
    return {"type": "button", "label": c["label"]} if c["type"] == "button" else c


async def layout(cfg, did=None):
    l = LOCKS.get(did)
    fa = await front()
    hide = set(cfg["devices"].get(did, {}).get("hide", cfg["hide_default"]))
    shown = [r for r in cfg["remotes"] if r["id"] not in hide]
    auto = remote_for(shown, l["app"] if l else fa)
    names = {**SEEN, **{m: r["name"] for r in cfg["remotes"] for m in r["match"]}}
    return {"host": socket.gethostname(), "os": {"Darwin": "macOS"}.get(OS, OS), "app": fa, "lock": l["app"] if l else "",
            "hid": cfg["host_id"], "addrs": addrs(cfg), "auto": auto["id"] if auto else "",
            "remotes": [{"id": r["id"], "name": r["name"], "cat": CATEGORIES.get(r["id"], "Apps"), "fav": r["fav"], "global": r["global"], "match": r["match"],
                         "controls": [public(c) for c in r["controls"]]} for r in shown],
            "gpad": labels(cfg["global_pad"]), "sounds": [{"id": s["id"], "name": s["name"]} for s in cfg["sounds"]],
            "apps": list(dict.fromkeys([*[m for r in cfg["remotes"] for m in r["match"]], *list(SEEN)[-12:]])), "names": names}


async def resolve(action, cfg, app, remote=None):
    r = remote if remote and remote["match"] else remote_for(cfg["remotes"], app)
    return (r and r["keys"].get(action)) or cfg["keys"].get(action)


def run_in_any(apps, fn, *args):
    for n, app in enumerate(apps):
        try:
            return run_in(app, fn, *args)
        except RuntimeError:
            if n == len(apps) - 1:
                raise


async def deliver(ws, fn, *args, apps=()):
    """Run an input action. Keys from an app's remote (or a locked phone) go to that app; ws=None means the app in front."""
    if ws is not None:
        l = lock_of(ws)
        apps = apps or ((l["app"],) if l else ())
        if apps and SW.get(CLIENTS.get(ws), True) and await front() not in apps:
            await asyncio.to_thread(run_in_any, apps, fn, *args)
            return
    await asyncio.to_thread(fn, *args)


async def run_button(b, cfg, ws, remote=None):
    """Run a button. Global buttons pass ws=None and always go to the app in front."""
    apps = tuple(remote["match"]) if remote else ()
    if b.get("sound"):
        await snd(sfx_play, b["sound"], cfg)
    elif b.get("text"):
        await deliver(ws, kb.type, b["text"], apps=apps)
    elif b.get("open"):
        await asyncio.to_thread(open_target, b["open"])
    else:
        combo = b.get("keys") or (await resolve(b.get("action", ""), cfg, await target(ws), remote) if ws else "")
        if combo:
            await deliver(ws, press, combo, apps=apps)


async def act(d, ws, cfg):
    global _want, _want_obs
    a = d.get("a")
    if (a in INPUT or a in cfg["keys"]) and ax_trusted() is False:
        raise RuntimeError(AX_MSG)
    remote = next((r for r in cfg["remotes"] if r["id"] == d.get("r")), None)
    if a == "ping":
        fa, l = await front(), lock_of(ws)
        if d.get("m"):
            _want = time.time()
        media, vol = await media_state()
        hide = set(cfg["devices"].get(CLIENTS.get(ws), {}).get("hide", []))
        auto = remote_for([r for r in cfg["remotes"] if r["id"] not in hide], l["app"] if l else fa)
        reply = {"pong": d["t"], "app": fa, "lock": l["app"] if l else "", "auto": auto["id"] if auto else "", "media": media, "vol": vol}
        if d.get("o"):  # the phone is showing an OBS panel
            _want_obs = time.time()
            if STATE["obs"] is None:
                await update_obs()
            reply["obs"] = STATE["obs"]
        await ws.send_json(reply)
    elif a == "lock":
        did, app = CLIENTS.get(ws), str(d.get("app", "")).strip().lower()[:60]
        SW[did] = bool(d.get("sw", True))
        if app:
            LOCKS[did] = {"app": app}
        else:
            LOCKS.pop(did, None)
        await ws.send_json({"layout": await layout(cfg, did)})
    elif a == "move":
        mouse.move(int(d["dx"]), int(d["dy"]))
    elif a == "scroll":
        mouse.scroll(0, int(d["dy"]))
    elif a == "click":
        mouse.click({"right": Button.right, "middle": Button.middle}.get(d.get("b"), Button.left))
    elif a == "mdown":
        mouse.press(Button.left)
    elif a == "mup":
        mouse.release(Button.left)
    elif a == "type":
        kb.type(str(d["text"])[:200])
    elif a == "key":
        press(str(d["k"]))
    elif a == "vol":
        vol_request(d["v"])
    elif a == "seek":
        await seek(float(d["pos"]))
        refresh_soon()
    elif a == "media" and d.get("k") in MEDIA:
        kb.tap(MEDIA[d["k"]])
        refresh_soon()
    elif a == "btn":
        if remote:
            c = remote["controls"][int(d["i"])]
            if c["type"] == "button":
                await run_button(c, cfg, ws, remote)
    elif a == "obs":
        if any(c["type"] == "obs" for r in cfg["remotes"] for c in r["controls"]):
            try:
                await obs_panel().do(str(d.get("op")), d.get("name"))
            finally:
                await update_obs()
    elif a == "gpad":
        await run_button(cfg["global_pad"][int(d["i"])], cfg, None)
    elif a == "sound":
        await snd(sfx_play, d.get("id"), cfg)
    elif a == "sstop":
        await snd(sfx_stop)
    elif a in cfg["keys"]:
        combo = await resolve(a, cfg, await target(ws), remote)
        if combo:
            await deliver(ws, press, combo, apps=tuple(remote["match"]) if remote else ())


PENDING, FAILS = {}, {}  # devices waiting for approval; wrong-PIN counts per address


def key_hash(k):
    return hashlib.sha256(k.encode()).hexdigest()


def same(a, b):  # constant-time comparison for any text
    return secrets.compare_digest(str(a).encode(), str(b).encode())


async def pair(ws, req, cfg, did):
    """Pair a new device using the pairing link: optional PIN, then approval on this computer. True if it may continue."""
    ip, q = req.remote or "?", req.query
    if cfg.get("pin"):
        n, ts = FAILS.get(ip, (0, 0))
        if n >= 5 and time.time() - ts < 300:
            await ws.send_json({"pair": "blocked"})
            await ws.close(code=4403)
            return False
        if not same(q.get("pin", ""), cfg["pin"]):
            if q.get("pin"):
                FAILS[ip] = (n + 1, time.time())
            await ws.send_json({"pair": "badpin" if q.get("pin") else "pin"})
            await ws.close(code=4402)
            return False
        FAILS.pop(ip, None)
    dev = cfg["devices"].get(did)
    legacy = bool(dev) and not dev.get("key_hash")  # paired before devices had their own keys
    if cfg.get("require_approval", True) and not legacy:
        name = (q.get("n") or "Phone")[:30]
        fut = asyncio.get_running_loop().create_future()
        PENDING[did] = {"name": name, "ip": ip, "fut": fut}
        await ws.send_json({"pair": "wait"})
        notify("New device", f"{name} wants to connect. Open Settings to approve it.")
        ok = False
        try:
            for _ in range(120):
                if ws.closed:
                    break
                try:
                    ok = await asyncio.wait_for(asyncio.shield(fut), 1)
                    break
                except asyncio.TimeoutError:
                    continue
        finally:
            PENDING.pop(did, None)
        if ws.closed:
            return False
        if not ok:
            await ws.send_json({"pair": "denied"})
            await ws.close(code=4403)
            return False
    key, cfg = secrets.token_urlsafe(24), load()
    cfg["devices"].setdefault(did, {"name": (q.get("n") or "Phone")[:30], "hide": list(cfg["hide_default"])})["key_hash"] = key_hash(key)
    save(cfg)
    await ws.send_json({"paired": {"key": key, "hid": cfg["host_id"]}})
    return True


async def ws_handler(req):
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(req)
    q, cfg = req.query, load()
    did = "".join(c for c in q.get("id", "") if c.isalnum() or c in "-_")[:40] or "unknown"
    dev, k = cfg["devices"].get(did), q.get("k", "")
    if k and dev and dev.get("key_hash") and same(key_hash(k), dev["key_hash"]):
        pass  # a device that was paired earlier
    elif q.get("t") and same(q["t"], cfg["token"]):
        if not await pair(ws, req, cfg, did):
            return ws
    else:
        await ws.close(code=4401)
        return ws
    CLIENTS[ws] = did
    try:
        await ws.send_json({"layout": await layout(load(), did)})
        async for m in ws:
            if m.type == WSMsgType.TEXT:
                try:
                    await act(json.loads(m.data), ws, load())
                except Exception as e:
                    if time.time() - LASTERR.get(ws, 0) > 3:  # one message at a time, not one per touch event
                        LASTERR[ws] = time.time()
                        print("error:", e)
                        try:
                            await ws.send_json({"err": str(e) if isinstance(e, RuntimeError) else "That didn’t work. Check Presenter Remote on your computer."})
                        except Exception:
                            pass
    finally:
        LASTERR.pop(ws, None)
        CLIENTS.pop(ws, None)
    return ws


async def hello(req):  # lets a phone recognize this computer on the network
    cfg = load()
    return web.json_response({"app": "presenter-remote", "hid": cfg["host_id"], "name": socket.gethostname(), "os": {"Darwin": "macOS"}.get(OS, OS)},
                             headers={"Access-Control-Allow-Origin": "*"})


async def phone_page(req):
    return web.FileResponse(BASE / "web" / "index.html")


# ---------- host settings page (this computer only) ----------
def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def link(cfg):
    return f"http://{lan_ip()}:{cfg['port']}/?t={cfg['token']}"


MDNS = {}


def link_local(cfg):
    return f"http://{MDNS['name']}:{cfg['port']}/?t={cfg['token']}" if MDNS.get("name") else ""


def addrs(cfg):
    out = [f"http://{lan_ip()}:{cfg['port']}"]
    if MDNS.get("name"):
        out.append(f"http://{MDNS['name']}:{cfg['port']}")
    return out


def mdns_start(cfg):
    """Announce a stable name like presenter-1a2b3c.local on the network, so the link keeps working when the IP address changes."""
    try:
        from zeroconf import IPVersion, ServiceInfo, Zeroconf
        name = f"presenter-{cfg['host_id']}"
        info = ServiceInfo("_http._tcp.local.", f"Presenter Remote {cfg['host_id']}._http._tcp.local.", addresses=[socket.inet_aton(lan_ip())],
                           port=cfg["port"], properties={"hid": cfg["host_id"]}, server=f"{name}.local.")
        zc = Zeroconf(ip_version=IPVersion.V4Only)
        zc.register_service(info)
        MDNS.update(zc=zc, name=f"{name}.local")
    except Exception as e:
        print("Stable network name unavailable:", e)


def local(h):
    async def w(req):
        if req.remote not in ("127.0.0.1", "::1") or req.host.rsplit(":", 1)[0] not in ("localhost", "127.0.0.1", "[::1]"):
            raise web.HTTPForbidden(text="This page is only available on the computer running Presenter Remote.")
        if req.method == "POST" and req.headers.get("X-Admin") != "1":
            raise web.HTTPForbidden()
        return await h(req)
    return w


@local
async def a_page(req):
    return web.FileResponse(BASE / "web" / "admin.html")


@local
async def a_data(req):
    cfg = load()
    return web.json_response({"cfg": {**{k: v for k, v in cfg.items() if k not in ("token", "port", "devices")},
                                          "devices": {i: {k: v for k, v in dv.items() if k != "key_hash"} for i, dv in cfg["devices"].items()}}, "seen": [{"k": k, "n": n} for k, n in list(SEEN.items())[-20:]],
                              "app": await front(), "phones": len(CLIENTS), "online": list(CLIENTS.values()), "access": ax_trusted(), "url": link(cfg),
                              "url_local": link_local(cfg), "templates": templates(), "pending": [{"id": i, "name": p["name"], "ip": p["ip"]} for i, p in PENDING.items()]})


@local
async def a_qr(req):
    try:
        import qrcode, qrcode.image.svg
    except ImportError:
        raise web.HTTPNotFound()
    buf = io.BytesIO()
    qrcode.make(link(load()), image_factory=qrcode.image.svg.SvgPathImage, box_size=10).save(buf)
    return web.Response(body=buf.getvalue(), content_type="image/svg+xml")


async def push_all(cfg):
    for ws, did in list(CLIENTS.items()):
        if not ws.closed:
            try:
                await ws.send_json({"layout": await layout(cfg, did)})
            except Exception:
                pass


@local
async def a_config(req):
    old = load()
    try:
        new = clean(await req.json(), old)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)
    for s in old["sounds"]:
        if s["id"] not in {x["id"] for x in new["sounds"]}:
            (SOUNDS / s["file"]).unlink(missing_ok=True)
    save(new)
    for ws, did in list(CLIENTS.items()):  # a removed device is signed out
        if did not in new["devices"]:
            await ws.close(code=4401)
    await push_all(new)
    return web.json_response({"ok": True})


@local
async def a_decide(req):
    d = await req.json()
    p = PENDING.get(str(d.get("id")))
    if p and not p["fut"].done():
        p["fut"].set_result(bool(d.get("ok")))
    return web.json_response({"ok": True})


def bad(msg):
    return web.json_response({"error": msg}, status=400)


@local
async def a_upload(req):
    fn = req.query.get("fn", "")
    ext = Path(fn).suffix.lower()
    if ext not in AUDIO:
        return bad("Choose an MP3 or WAV file.")
    cfg = load()
    s = add_sound(cfg, req.query.get("name") or Path(fn).stem, await req.read(), ext)
    await push_all(cfg)
    return web.json_response(s)


@local
async def a_link(req):
    d = await req.json()
    url = str(d.get("url", "")).strip()
    if not url.startswith(("http://", "https://")):
        return bad("Enter a link that starts with http:// or https://.")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60), connector=aiohttp.TCPConnector(ssl=updater.ssl_context())) as ses, ses.get(url) as r:
            if r.status != 200:
                return bad(f"The link returned error {r.status}.")
            ext = CTYPES.get(r.headers.get("Content-Type", "").split(";")[0].strip().lower()) or Path(urlparse(url).path).suffix.lower()
            if ext not in AUDIO:
                return bad("That link doesn’t point to an MP3 or WAV file.")
            if (r.content_length or 0) > MAXSND:
                return bad("That file is larger than 50 MB.")
            data = await r.read()
    except aiohttp.ClientError as e:
        return bad(f"Couldn’t download the file: {e}")
    if len(data) > MAXSND:
        return bad("That file is larger than 50 MB.")
    cfg = load()
    name = str(d.get("name", "")).strip() or Path(urlparse(url).path).stem
    s = add_sound(cfg, name, data, ext)
    await push_all(cfg)
    return web.json_response(s)


@local
async def a_play(req):
    d = await req.json()
    try:
        await (snd(sfx_stop) if d.get("stop") else snd(sfx_play, d.get("id"), load()))
    except Exception as e:
        return bad(f"Couldn’t play the sound: {e}")
    return web.json_response({"ok": True})


@local
async def a_perm_open(req):
    if OS == "Darwin":
        await asyncio.to_thread(ax_trusted, True)  # shows the system prompt if you haven't decided yet
        subprocess.Popen(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"])
    return web.json_response({"ok": True})


@local
async def a_export(req):
    r = (await req.json()).get("remote") or {}
    name = "".join(c for c in str(r.get("name", "")) if c.isalnum() or c in " -_").strip() or "remote"
    folder = Path.home() / "Downloads"
    folder.mkdir(exist_ok=True)
    path, n = folder / f"{name}.remote.json", 2
    while path.exists():
        path, n = folder / f"{name} {n}.remote.json", n + 1
    path.write_text(json.dumps({"presenter_remote": 1, "remote": {k: r.get(k) for k in ("name", "match", "keys", "global", "controls")}},
                               indent=2, ensure_ascii=False), encoding="utf-8")
    return web.json_response({"path": str(path)})


@local
async def a_obs_test(req):
    d = await req.json()
    port = int(d.get("port") or 4455) if str(d.get("port") or "4455").isdigit() else 4455
    probe = obs.OBS(lambda: {"port": port, "password": str(d.get("password", "")), "screen": 2})
    try:
        return web.json_response({"version": await probe.version()})
    except RuntimeError as e:
        return bad(str(e))
    finally:
        await probe.close()


@local
async def a_newtoken(req):
    cfg = load()
    cfg["token"] = secrets.token_urlsafe(12)
    save(cfg)  # devices that are already paired keep working; only the old link and QR code stop working
    return web.json_response({"url": link(cfg), "url_local": link_local(cfg)})


def build():
    app = web.Application(client_max_size=MAXSND + 1024)
    app.cleanup_ctx.append(poller)
    app.cleanup_ctx.append(upd_loop)
    app.add_routes([web.get("/ws", ws_handler), web.get("/", phone_page), web.get("/admin", a_page), web.get("/admin/data", a_data),
                    web.get("/admin/qr.svg", a_qr), web.post("/admin/config", a_config), web.post("/admin/sound/upload", a_upload), web.post("/admin/sound/link", a_link),
                    web.post("/admin/sound/play", a_play), web.post("/admin/newtoken", a_newtoken), web.post("/admin/obs/test", a_obs_test), web.post("/admin/export", a_export), web.post("/admin/pair/decide", a_decide), web.get("/hello", hello), web.post("/admin/permissions/open", a_perm_open),
                    web.get("/admin/update", a_upd), web.post("/admin/update/check", a_upd_check), web.post("/admin/update/install", a_upd_install)])
    return app


# ---------- updates ----------
UPD, TRAY = {"info": None, "ready": False, "error": ""}, None


def upd_state():
    return {"version": VERSION, "repo": updater.repo(), "frozen": FROZEN, "info": UPD["info"], "ready": UPD["ready"], "error": UPD["error"]}


def notify(title, msg):
    try:
        if TRAY:
            TRAY.notify(msg, title)
    except Exception:
        pass


def upd_check_sync(download):
    info = updater.check()
    UPD["info"], UPD["error"] = info, info.get("error", "")
    if info.get("available") and download and FROZEN and not UPD["ready"]:
        try:
            updater.download(info, DATA)
            UPD["ready"] = True
            notify("Update ready", f"Version {info['latest']} is ready. Choose Restart to Install Update from the tray menu, or it will install the next time Presenter Remote starts.")
        except Exception as e:
            UPD["error"] = str(e)


async def upd_loop(app):  # checks at start and every 12 hours (packaged app only)
    async def loop():
        await asyncio.sleep(8)
        while True:
            await asyncio.to_thread(upd_check_sync, load().get("auto_update", True))
            await asyncio.sleep(12 * 3600)
    task = asyncio.create_task(loop()) if FROZEN else None
    yield
    if task:
        task.cancel()


@local
async def a_upd(req):
    return web.json_response(upd_state())


@local
async def a_upd_check(req):
    await asyncio.to_thread(upd_check_sync, False)
    return web.json_response(upd_state())


@local
async def a_upd_install(req):
    if not FROZEN:
        return bad("Automatic updates are only available in the packaged app. Download the latest release from GitHub.")
    try:
        if not UPD["ready"]:
            await asyncio.to_thread(upd_check_sync, True)
        if not UPD["ready"]:
            return bad(UPD["error"] or "You’re already up to date.")
        await asyncio.to_thread(updater.apply, DATA)
    except Exception as e:
        return bad(str(e))
    asyncio.get_running_loop().call_later(0.6, os._exit, 0)
    return web.json_response({"ok": True})


def pyexe():
    w = Path(sys.executable).with_name("pythonw.exe")
    return str(w) if OS == "Windows" and w.exists() else sys.executable


def spawn(*args):
    kw = {"creationflags": 0x208} if OS == "Windows" else {"start_new_session": True}
    cmd = [sys.executable, *args] if FROZEN else [pyexe(), str(Path(__file__).resolve()), *args]
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True, **kw)


def port_open(port):
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def app_window_exe():
    """Windows: Edge (always installed on Windows 10/11) or Chrome, to show the settings in a window of their own."""
    if OS != "Windows":
        return None
    for rel in (("Microsoft", "Edge", "Application", "msedge.exe"), ("Google", "Chrome", "Application", "chrome.exe")):
        for var in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
            root = os.environ.get(var)
            if root and Path(root, *rel).exists():
                return str(Path(root, *rel))
    return None


def show_window(cfg):
    url = f"http://127.0.0.1:{cfg['port']}/admin"
    exe = app_window_exe()
    if exe:
        subprocess.Popen([exe, f"--app={url}", "--window-size=1100,760"])
        return
    try:
        import webview
    except ImportError:
        webbrowser.open(url)
        return
    webview.create_window("Presenter Remote", url, width=1100, height=740, min_size=(900, 600))
    webview.start()


def tray_icon():
    global TRAY
    import pystray
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((6, 6, 58, 58), 14, fill=(31, 111, 235, 255))
    d.polygon([(26, 18), (26, 46), (47, 32)], fill=(255, 255, 255, 255))

    def check(icon, item):
        def run():
            upd_check_sync(False)
            i = UPD["info"] or {}
            notify("Presenter Remote", UPD["error"] or (f"Version {i['latest']} is available. Open Settings > Updates to install it." if i.get("available") else "You’re up to date."))
        threading.Thread(target=run, daemon=True).start()

    def restart(icon, item):
        try:
            updater.apply(DATA)
        except Exception as e:
            notify("Update not installed", str(e))
            return
        os._exit(0)

    TRAY = pystray.Icon("presenter-remote", img, "Presenter Remote",
                        pystray.Menu(pystray.MenuItem("Open Settings", lambda: spawn("--window"), default=True),
                                     pystray.MenuItem("Restart to Install Update", restart, visible=lambda item: UPD["ready"]),
                                     pystray.MenuItem("Check for Updates", check),
                                     pystray.MenuItem("Quit Presenter Remote", lambda icon: icon.stop())))
    return TRAY


def run_server(app, cfg):
    web.run_app(app, host="0.0.0.0", port=cfg["port"], print=None, handle_signals=False)


if __name__ == "__main__":
    cfg, argv = load(), sys.argv[1:]
    if "--window" in argv:
        show_window(cfg)
    elif port_open(cfg["port"]):  # already running: just open the settings
        spawn("--window")
    elif not FROZEN and "--child" not in argv and "--foreground" not in argv:  # leave the terminal
        spawn("--child", *argv)
    else:
        if "--foreground" in argv:
            print(f"Settings: http://localhost:{cfg['port']}/admin")
        else:
            sys.stdout = sys.stderr = open(DATA / "host.log", "a", buffering=1, encoding="utf-8")
        if FROZEN and updater.staged(DATA):  # an update was downloaded earlier: install it now
            try:
                updater.apply(DATA)
                sys.exit(0)
            except Exception as e:
                print("Update not installed:", e)
        app = build()
        threading.Thread(target=mdns_start, args=(cfg,), daemon=True).start()
        if OS == "Darwin":  # ask for Accessibility access at the first start
            threading.Timer(3, lambda: ax_trusted() is False and ax_trusted(True)).start()
        if "--no-window" not in argv:
            threading.Timer(1.5, spawn, args=("--window",)).start()
        try:
            icon = tray_icon()
        except Exception as e:
            icon = None
            print("No tray icon:", e)
        if icon:
            threading.Thread(target=run_server, args=(app, cfg), daemon=True).start()
            icon.run()
        else:
            run_server(app, cfg)
