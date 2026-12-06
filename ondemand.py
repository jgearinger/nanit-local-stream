#!/usr/bin/python3
"""On-demand front door for the Nanit bridge.

Viewers (Scrypted, or anything that plays RTMP) connect to LISTEN_IP:LISTEN_PORT.
The "nanit" container idles (sleep) with nothing connected to Nanit. When a
viewer arrives this listener launches the bridge program inside the container
(docker exec, ~0.2 s), waits for the camera to begin sending video, then passes
the viewer through to the bridge on BRIDGE_PORT. When no viewer has been
connected for IDLE seconds it stops the bridge program, which frees the
camera's app-connection slot.

Configuration is by environment variable (see nanit-ondemand.service).
Needs Python 3.7+ and the docker CLI. No third-party packages.
"""
import asyncio
import logging
import logging.handlers
import os
import sys
import time

LISTEN_IP = os.environ["LISTEN_IP"]                      # LAN address of this machine
LISTEN = (LISTEN_IP, int(os.environ.get("LISTEN_PORT", "1936")))   # where viewers connect
BRIDGE = (LISTEN_IP, int(os.environ.get("BRIDGE_PORT", "1937")))   # where the container is published
DOCKER = os.environ.get("DOCKER", "docker")
NAME = os.environ.get("CONTAINER", "nanit")
APP = "/app/bin/nanit"
IDLE = int(os.environ.get("IDLE", "180"))   # seconds without viewers before the bridge is stopped
WAIT = int(os.environ.get("WAIT", "40"))    # seconds to wait for the camera after asking it to stream
LOGFILE = os.environ.get("LOGFILE", "ondemand.log")

log = logging.getLogger("ondemand")
log.setLevel(logging.INFO)
_h = logging.handlers.RotatingFileHandler(LOGFILE, maxBytes=400000, backupCount=1)
_h.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
log.addHandler(_h)


class S:
    clients = 0
    fails = 0
    last_try = 0.0
    idle_task = None
    proc = None       # the "docker exec" running the bridge program
    reader = None


async def docker(*args):
    p = await asyncio.create_subprocess_exec(
        DOCKER, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await p.communicate()
    return p.returncode, out.decode(errors="replace").strip()


def running():
    return S.proc is not None and S.proc.returncode is None


async def read_bridge(p):
    """Track whether the camera is publishing from the bridge's own output."""
    async for raw in p.stdout:
        line = raw.decode(errors="replace")
        if "New stream publisher connected" in line:
            publishing.set()
            log.info("camera is sending video")
        elif "Publisher stream closed" in line:
            publishing.clear()
            log.info("camera stopped sending video")
        elif "Too many app connections" in line:
            log.info("camera refused: too many Nanit app connections")
    await p.wait()
    publishing.clear()


async def stop_bridge():
    """Stop the bridge program; the container itself keeps idling."""
    publishing.clear()
    await docker("exec", NAME, "sh", "-c", "kill $(pidof nanit) 2>/dev/null; true")
    p = S.proc
    if p is not None and p.returncode is None:
        try:
            await asyncio.wait_for(p.wait(), 5)
        except asyncio.TimeoutError:
            await docker("exec", NAME, "sh", "-c", "kill -9 $(pidof nanit) 2>/dev/null; true")
            try:
                p.kill()
            except ProcessLookupError:
                pass
    S.proc = None


async def start_bridge():
    for attempt in (1, 2):
        p = await asyncio.create_subprocess_exec(
            DOCKER, "exec", NAME, APP,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            await asyncio.wait_for(p.wait(), 0.4)
        except asyncio.TimeoutError:
            S.proc = p
            S.reader = asyncio.ensure_future(read_bridge(p))
            return
        # exited at once: the container is probably not up (e.g. after a reboot)
        if attempt == 1:
            log.info("bridge container was not running; starting it")
            await docker("start", NAME)
    log.info("could not launch the bridge program")


def cooling_down():
    """After a failed request, back off (60 s, doubling, max 10 min) before asking again."""
    if not S.fails:
        return 0
    wait = min(600, 60 * 2 ** (S.fails - 1))
    left = S.last_try + wait - time.time()
    return int(left) if left >= 1 else 0


async def ensure_stream():
    """Make sure the bridge is up and the camera is publishing. True on success."""
    async with lock:
        if running():
            try:
                await asyncio.wait_for(publishing.wait(), 3)
                return True
            except asyncio.TimeoutError:
                pass
            left = cooling_down()
            if left:
                log.info("no video and last request failed; next retry in %ds", left)
                return False
            log.info("bridge is up but camera is not sending; asking again")
            S.last_try = time.time()
            await stop_bridge()
        else:
            left = cooling_down()
            if left:
                log.info("last request failed; next retry in %ds", left)
                return False
            log.info("viewer arrived; starting bridge")
            S.last_try = time.time()
        await start_bridge()
        try:
            await asyncio.wait_for(publishing.wait(), WAIT)
            log.info("video ready %.1fs after request", time.time() - S.last_try)
            S.fails = 0
            return True
        except asyncio.TimeoutError:
            S.fails += 1
            log.info("camera sent no video within %ds (camera off, or app connection limit); failure #%d",
                     WAIT, S.fails)
            return False


async def idle_stop():
    try:
        await asyncio.sleep(IDLE)
    except asyncio.CancelledError:
        return
    async with lock:
        if S.clients == 0 and running():
            await stop_bridge()
            log.info("no viewers for %ds; bridge stopped", IDLE)


def schedule_idle():
    if S.idle_task:
        S.idle_task.cancel()
    S.idle_task = asyncio.ensure_future(idle_stop())


async def pipe(reader, writer):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass


async def handle(reader, writer):
    t0 = time.time()
    S.clients += 1
    if S.idle_task:
        S.idle_task.cancel()
        S.idle_task = None
    bw = None
    passed = False
    try:
        if await ensure_stream():
            br, bw = await asyncio.open_connection(*BRIDGE)
            passed = True
            a = asyncio.ensure_future(pipe(reader, bw))
            b = asyncio.ensure_future(pipe(br, writer))
            await asyncio.wait([a, b], return_when=asyncio.FIRST_COMPLETED)
            a.cancel()
            b.cancel()
    except Exception as e:
        log.info("viewer error: %r", e)
    finally:
        for w in (writer, bw):
            if w:
                try:
                    w.close()
                except Exception:
                    pass
        S.clients -= 1
        if passed:
            log.info("viewer left after %.0fs (%d still watching)", time.time() - t0, S.clients)
        if S.clients == 0:
            schedule_idle()


# --- camera on/off switch (same switch as the Nanit app) ----------------------
# GET /camera -> "on" or "off";  POST /camera with body "on" or "off" switches it.
# Local only: meant for Home Assistant running on this machine.
CONTROL = ("127.0.0.1", int(os.environ.get("CONTROL_PORT", "1938")))
CAMERA = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "camera.py")]
STATE_TTL = 240   # seconds a state reading is reused, so polling does not keep opening connections


class Cam:
    state = None
    at = 0.0
    lock = None


async def camera(action):
    async with Cam.lock:
        if action == "state" and Cam.state and time.time() - Cam.at < STATE_TTL:
            return Cam.state
        p = await asyncio.create_subprocess_exec(
            *CAMERA, action, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await p.communicate()
        if p.returncode:
            log.warning("camera %s failed: %s", action, err.decode(errors="replace").strip())
            return None
        Cam.state, Cam.at = out.decode().strip(), time.time()
        if action != "state":
            log.info("camera switched %s", Cam.state)
            if Cam.state == "on":
                S.fails = 0          # let the next viewer try straight away
        return Cam.state


async def control(reader, writer):
    code, text = "400 Bad Request", "use GET /camera, or POST /camera with on or off"
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        method, path = head.split(b" ", 2)[:2]
        length = 0
        for line in head.split(b"\r\n")[1:]:
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        body = (await asyncio.wait_for(reader.readexactly(length), 5)).decode().strip().lower() if 0 < length < 16 else ""
        action = "state" if method == b"GET" else body if method == b"POST" and body in ("on", "off") else None
        if path == b"/camera" and action:
            state = await camera(action)
            code, text = ("200 OK", state) if state else ("502 Bad Gateway", "camera did not answer")
    except Exception as e:
        log.warning("control request failed: %r", e)
    try:
        writer.write(("HTTP/1.1 %s\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
                      % (code, len(text), text)).encode())
        await writer.drain()
    except Exception:
        pass
    writer.close()


async def main():
    global lock, publishing
    lock = asyncio.Lock()
    publishing = asyncio.Event()
    # nothing should be connected to Nanit until a viewer asks
    await docker("exec", NAME, "sh", "-c", "kill $(pidof nanit) 2>/dev/null; true")
    server = await asyncio.start_server(handle, *LISTEN)
    Cam.lock = asyncio.Lock()
    switch = await asyncio.start_server(control, *CONTROL)
    log.info("listening on %s:%d, bridge at %s:%d", *LISTEN, *BRIDGE)
    async with server:
        await server.serve_forever()


asyncio.run(main())
