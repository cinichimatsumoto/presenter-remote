#!/usr/bin/env python3
"""Presenter Remote host: serves the phone app and the host settings page, and turns phone actions into keys and mouse moves."""
import asyncio, io, json, os, platform, secrets, shutil, socket, subprocess, sys, threading, time, webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse
from pathlib import Path
import aiohttp
from aiohttp import web, WSMsgType
from pynput.keyboard import Controller as Keyboard, Key
from pynput.mouse import Controller as Mouse, Button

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
CLIENTS, SEEN = {}, set()
TABS = ("present", "pad", "media", "mouse", "sounds")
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


def load():
    global _cfg
    if not CFG.exists():
        shutil.copy(BASE / "config.default.json", CFG)
    if _cfg[1] is not None and CFG.stat().st_mtime == _cfg[0]:
        return _cfg[1]
    cfg = json.loads(CFG.read_text(encoding="utf-8"))
    changed = False
    if "default" not in cfg:  # older layout: keys / apps / pad
        cfg["default"] = {"keys": cfg.pop("keys", {}), "pad": cfg.pop("pad", [])}
        cfg["apps"] = {k: {"keys": v} for k, v in cfg.get("apps", {}).items()}
        changed = True
    cfg.setdefault("apps", {})
    cfg.setdefault("devices", {})
    cfg.setdefault("sounds", [])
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
    def pad(l):
        out = []
        for b in l:
            label = str(b.get("label", "")).strip()[:40]
            if label:
                k = next((k for k in ("keys", "text", "open", "action") if k in b), "keys")
                out.append({"label": label, k: str(b.get(k, ""))})
        return out
    snd = {s["id"]: s for s in old["sounds"]}
    out = {"port": old["port"], "token": old["token"],
           "tabs": [t for t in d.get("tabs", []) if t in TABS], "auto_update": bool(d.get("auto_update", old.get("auto_update", True))),
           "devices": {i: {"name": str(v.get("name", "Phone"))[:30], "tabs": [t for t in v.get("tabs", []) if t in TABS]}
                       for i, v in d.get("devices", {}).items() if i in old["devices"]},
           "default": {"keys": keys(d["default"]["keys"]), "pad": pad(d["default"]["pad"])}, "apps": {},
           "sounds": [{**snd[s["id"]], "name": str(s.get("name", "Sound")).strip()[:40] or "Sound"} for s in d.get("sounds", []) if s.get("id") in snd]}
    for n, p in d["apps"].items():
        n = str(n).lower().strip()
        if n:
            out["apps"][n] = {"keys": keys(p.get("keys", {})), **({"pad": pad(p["pad"])} if "pad" in p else {})}
    return out


# ---------- input ----------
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
    name = name.lower()
    name = name[:-4] if name.endswith(".exe") else name
    if name:
        SEEN.add(name)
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


STATE, BG, _want = {"media": None, "vol": None}, set(), 0.0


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
            if CLIENTS and time.time() - _want < 6:
                await update_state()
            await asyncio.sleep(1.5)
    task = asyncio.create_task(loop())
    yield
    task.cancel()


def refresh_soon():
    async def go():
        await asyncio.sleep(0.4)
        await update_state()
    task = asyncio.ensure_future(go())
    BG.add(task)
    task.add_done_callback(BG.discard)


async def media_state():
    return STATE["media"], STATE["vol"]


def vol_set(v):
    {"Windows": win_vol, "Darwin": mac_vol}.get(OS, lambda x: None)(v)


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
            raise RuntimeError("Windows could not open this sound file.")
        _alias.append(a)
        mci(f"play {a}")
    else:
        raise RuntimeError("Sounds play on Windows and macOS only.")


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
def pad_for(cfg, app):
    p = cfg["apps"].get(app)
    return (app, p["pad"]) if p is not None and "pad" in p else ("default", cfg["default"]["pad"])


async def layout(cfg, did=None):
    app = await front()
    pk, pad = pad_for(cfg, app)
    return {"host": socket.gethostname(), "os": OS, "tabs": cfg["devices"].get(did, {}).get("tabs", cfg["tabs"]), "app": app,
            "pad": {"pk": pk, "labels": [b["label"] for b in pad]},
            "sounds": [{"id": s["id"], "name": s["name"]} for s in cfg["sounds"]]}


async def resolve(action, cfg):
    app = await front()
    return cfg["apps"].get(app, {}).get("keys", {}).get(action) or cfg["default"]["keys"].get(action)


async def act(d, ws, cfg):
    global _want
    a = d.get("a")
    if a == "ping":
        app = await front()
        pk, pad = pad_for(cfg, app)
        if d.get("m"):
            _want = time.time()
        media, vol = await media_state()
        r = {"pong": d["t"], "app": app, "media": media, "vol": vol}
        if d.get("pk") != pk:
            r["pad"] = {"pk": pk, "labels": [b["label"] for b in pad]}
        await ws.send_json(r)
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
        await asyncio.to_thread(vol_set, int(d["v"]))
        refresh_soon()
    elif a == "seek":
        await seek(float(d["pos"]))
        refresh_soon()
    elif a == "media" and d.get("k") in MEDIA:
        kb.tap(MEDIA[d["k"]])
        refresh_soon()
    elif a == "pad":
        pk = d.get("pk", "default")
        pad = cfg["default"]["pad"] if pk == "default" else cfg["apps"].get(pk, {}).get("pad", [])
        b = pad[int(d["i"])]
        if b.get("text"):
            kb.type(b["text"])
        elif b.get("open"):
            await asyncio.to_thread(open_target, b["open"])
        else:
            combo = b["keys"] if b.get("keys") else await resolve(b.get("action", ""), cfg)
            if combo:
                press(combo)
    elif a == "sound":
        await snd(sfx_play, d.get("id"), cfg)
    elif a == "sstop":
        await snd(sfx_stop)
    elif a in cfg["default"]["keys"]:
        combo = await resolve(a, cfg)
        if combo:
            press(combo)


async def ws_handler(req):
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(req)
    if not secrets.compare_digest(req.query.get("t", ""), load()["token"]):
        await ws.close(code=4401)
        return ws
    did = "".join(c for c in req.query.get("id", "") if c.isalnum() or c in "-_")[:40] or "unknown"
    cfg = load()
    if did not in cfg["devices"]:
        cfg["devices"][did] = {"name": (req.query.get("n") or "Phone")[:30], "tabs": list(cfg["tabs"])}
        save(cfg)
    CLIENTS[ws] = did
    try:
        await ws.send_json({"layout": await layout(load(), did)})
        async for m in ws:
            if m.type == WSMsgType.TEXT:
                try:
                    await act(json.loads(m.data), ws, load())
                except Exception as e:
                    print("error:", e)
    finally:
        CLIENTS.pop(ws, None)
    return ws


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


def local(h):
    async def w(req):
        if req.remote not in ("127.0.0.1", "::1") or req.host.rsplit(":", 1)[0] not in ("localhost", "127.0.0.1", "[::1]"):
            raise web.HTTPForbidden(text="Open this page on the host computer.")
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
    return web.json_response({"cfg": {k: v for k, v in cfg.items() if k not in ("token", "port")}, "seen": sorted(SEEN),
                              "app": await front(), "phones": len(CLIENTS), "online": list(CLIENTS.values()), "url": link(cfg)})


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
        await ws.send_json({"layout": await layout(cfg, did)})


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
    await push_all(new)
    return web.json_response({"ok": True})


def bad(msg):
    return web.json_response({"error": msg}, status=400)


@local
async def a_upload(req):
    fn = req.query.get("fn", "")
    ext = Path(fn).suffix.lower()
    if ext not in AUDIO:
        return bad("Use an mp3 or wav file.")
    cfg = load()
    s = add_sound(cfg, req.query.get("name") or Path(fn).stem, await req.read(), ext)
    await push_all(cfg)
    return web.json_response(s)


@local
async def a_link(req):
    d = await req.json()
    url = str(d.get("url", "")).strip()
    if not url.startswith(("http://", "https://")):
        return bad("Enter a link that starts with http:// or https://")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as ses, ses.get(url) as r:
            if r.status != 200:
                return bad(f"The link answered with error {r.status}.")
            ext = CTYPES.get(r.headers.get("Content-Type", "").split(";")[0].strip().lower()) or Path(urlparse(url).path).suffix.lower()
            if ext not in AUDIO:
                return bad("That link is not a direct mp3 or wav file.")
            if (r.content_length or 0) > MAXSND:
                return bad("That file is larger than 50 MB.")
            data = await r.read()
    except aiohttp.ClientError as e:
        return bad(f"Could not download it: {e}")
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
        return bad(f"Could not play it: {e}")
    return web.json_response({"ok": True})


@local
async def a_newtoken(req):
    cfg = load()
    cfg["token"] = secrets.token_urlsafe(12)
    save(cfg)
    for ws in list(CLIENTS):
        await ws.close(code=4401)
    return web.json_response({"url": link(cfg)})


def build():
    app = web.Application(client_max_size=MAXSND + 1024)
    app.cleanup_ctx.append(poller)
    app.cleanup_ctx.append(upd_loop)
    app.add_routes([web.get("/ws", ws_handler), web.get("/", phone_page), web.get("/admin", a_page), web.get("/admin/data", a_data),
                    web.get("/admin/qr.svg", a_qr), web.post("/admin/config", a_config), web.post("/admin/sound/upload", a_upload), web.post("/admin/sound/link", a_link),
                    web.post("/admin/sound/play", a_play), web.post("/admin/newtoken", a_newtoken),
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
            notify("Presenter Remote", f"Version {info['latest']} is ready. It installs when you restart (tray menu: Restart to install update).")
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
        return bad("Updates install in the packaged app only. Download the newest release from GitHub.")
    try:
        if not UPD["ready"]:
            await asyncio.to_thread(upd_check_sync, True)
        if not UPD["ready"]:
            return bad(UPD["error"] or "You already have the newest version.")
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


def show_window(cfg):
    url = f"http://127.0.0.1:{cfg['port']}/admin"
    try:
        import webview
    except ImportError:
        webbrowser.open(url)
        return
    webview.create_window("Presenter Host", url, width=1100, height=740, min_size=(900, 600))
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
            notify("Presenter Remote", UPD["error"] or (f"Version {i['latest']} is available. Open settings > About and updates to install." if i.get("available") else "You have the newest version."))
        threading.Thread(target=run, daemon=True).start()

    def restart(icon, item):
        try:
            updater.apply(DATA)
        except Exception as e:
            notify("Update failed", str(e))
            return
        os._exit(0)

    TRAY = pystray.Icon("presenter-remote", img, "Presenter Remote",
                        pystray.Menu(pystray.MenuItem("Open settings", lambda: spawn("--window"), default=True),
                                     pystray.MenuItem("Restart to install update", restart, visible=lambda item: UPD["ready"]),
                                     pystray.MenuItem("Check for updates", check),
                                     pystray.MenuItem("Quit", lambda icon: icon.stop())))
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
