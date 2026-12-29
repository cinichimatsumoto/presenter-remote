"""OBS Studio integration over its built-in WebSocket server (obs-websocket 5, OBS 28 and later)."""
import asyncio, base64, hashlib, json
import aiohttp

PROGRAM = "OBS_WEBSOCKET_VIDEO_MIX_TYPE_PROGRAM"


class OBSError(RuntimeError):
    pass


def _b64sha(text):
    return base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()


class OBS:
    def __init__(self, settings, close_projector=None):
        self.settings, self.close_projector = settings, close_projector  # settings() -> {"port", "password", "screen"}
        self.session = self.ws = self.key = None
        self.n, self.projector, self.lock = 0, False, asyncio.Lock()

    async def close(self):
        if self.ws is not None:
            await self.ws.close()
        if self.session is not None:
            await self.session.close()
        self.session = self.ws = None

    async def _recv(self):
        m = await asyncio.wait_for(self.ws.receive(), 4)
        if m.type != aiohttp.WSMsgType.TEXT:
            raise OBSError("The WebSocket password is wrong. Check it in Presenter Remote under Integrations." if self.ws.close_code == 4009
                           else "OBS closed the connection.")
        return json.loads(m.data)

    async def _connect(self):
        s = self.settings()
        key = (s["port"], s["password"])
        if self.ws is not None and not self.ws.closed and self.key == key:
            return
        await self.close()
        self.session = aiohttp.ClientSession()
        try:
            self.ws = await asyncio.wait_for(self.session.ws_connect(f"ws://127.0.0.1:{s['port']}"), 3)
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            await self.close()
            raise OBSError("Open OBS on the computer and turn on Tools > WebSocket Server Settings.")
        hello = await self._recv()
        identify, auth = {"rpcVersion": 1, "eventSubscriptions": 0}, hello["d"].get("authentication")
        if auth:
            identify["authentication"] = _b64sha(_b64sha(s["password"] + auth["salt"]) + auth["challenge"])
        await self.ws.send_json({"op": 1, "d": identify})
        await self._recv()  # "identified", or the connection closes with a bad password
        self.key, self.projector = key, False

    async def _call(self, kind, data=None):
        self.n += 1
        rid = str(self.n)
        await self.ws.send_json({"op": 6, "d": {"requestType": kind, "requestId": rid, **({"requestData": data} if data else {})}})
        while True:
            msg = await self._recv()
            if msg.get("op") == 7 and msg["d"].get("requestId") == rid:
                status = msg["d"]["requestStatus"]
                if not status.get("result"):
                    raise OBSError(status.get("comment") or f"OBS couldn’t do that ({kind}).")
                return msg["d"].get("responseData") or {}

    async def _run(self, job):
        async with self.lock:
            try:
                await self._connect()
                return await job()
            except OBSError:
                if self.ws is not None and self.ws.closed:
                    await self.close()
                raise
            except Exception as e:
                await self.close()
                raise OBSError("Lost the connection to OBS.") from e

    async def state(self):
        """Everything the phone shows. Never raises."""
        async def job():
            scenes = await self._call("GetSceneList")
            studio = (await self._call("GetStudioModeEnabled")).get("studioModeEnabled", False)
            record, stream = await self._call("GetRecordStatus"), await self._call("GetStreamStatus")
            audio = []
            for name in dict.fromkeys(v for v in (await self._call("GetSpecialInputs")).values() if v):
                audio.append({"name": name, "muted": (await self._call("GetInputMute", {"inputName": name})).get("inputMuted", False)})
            ordered = sorted(scenes.get("scenes", []), key=lambda x: -x.get("sceneIndex", 0))  # the order OBS shows them
            return {"ok": True, "scenes": [x["sceneName"] for x in ordered], "program": scenes.get("currentProgramSceneName"),
                    "preview": scenes.get("currentPreviewSceneName") if studio else None, "studio": studio,
                    "record": {"on": record.get("outputActive", False), "time": record.get("outputTimecode", "")[:8]},
                    "stream": {"on": stream.get("outputActive", False), "time": stream.get("outputTimecode", "")[:8]},
                    "audio": audio, "projector": self.projector, "screen": self.settings()["screen"]}
        try:
            return await self._run(job)
        except OBSError as e:
            return {"ok": False, "error": str(e)}

    async def do(self, op, name=None):
        async def job():
            if op == "scene":
                studio = (await self._call("GetStudioModeEnabled")).get("studioModeEnabled", False)
                await self._call("SetCurrentPreviewScene" if studio else "SetCurrentProgramScene", {"sceneName": name})
            elif op == "transition":
                await self._call("TriggerStudioModeTransition")
            elif op in ("record", "stream"):
                await self._call("ToggleRecord" if op == "record" else "ToggleStream")
            elif op == "mute":
                await self._call("ToggleInputMute", {"inputName": name})
            elif op == "projector" and self.projector:
                self.projector = False
                await self.close_projector()
            elif op == "projector":
                screen = self.settings()["screen"]
                monitors = (await self._call("GetMonitorList")).get("monitors", [])
                if len(monitors) < screen:
                    raise OBSError(f"Screen {screen} isn’t connected. OBS sees {len(monitors)}.")
                await self._call("OpenVideoMixProjector", {"videoMixType": PROGRAM, "monitorIndex": screen - 1})
                self.projector = True
        await self._run(job)

    async def version(self):
        async def job():
            return (await self._call("GetVersion")).get("obsVersion", "")
        return await self._run(job)
