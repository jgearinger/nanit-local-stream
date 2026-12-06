#!/usr/bin/python3
"""Turn a Nanit camera on or off (the same switch as the Nanit app), or read its state.

    camera.py state|on|off

Uses the sign-in the bridge already saved in session.json. The camera is picked
from that file (first baby) unless CAMERA_UID is set. Python 3 standard library only.
Prints "on" or "off"; exits non-zero on failure.
"""
import base64, json, os, socket, ssl, struct, sys, time, urllib.request, urllib.error

SESSION = os.environ.get("SESSION", "/volume1/docker/nanit/session.json")
HOST = "api.nanit.com"
GET_SETTINGS, PUT_SETTINGS = 4, 5


# --- minimal protobuf -------------------------------------------------------
def varint(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def num(field, value):
    return varint(field << 3) + varint(value)


def sub(field, payload):
    return varint((field << 3) | 2) + varint(len(payload)) + payload


def parse(buf):
    i, out = 0, {}

    def rv():
        nonlocal i
        v, shift = 0, 0
        while True:
            b = buf[i]
            i += 1
            v |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                return v

    while i < len(buf):
        key = rv()
        field, wt = key >> 3, key & 7
        if wt == 0:
            out[field] = rv()
        elif wt == 2:
            n = rv()
            out[field] = buf[i:i + n]
            i += n
        elif wt == 5:
            i += 4
        elif wt == 1:
            i += 8
        else:
            raise ValueError("unexpected wire type %d" % wt)
    return out


# --- minimal websocket ------------------------------------------------------
def recv_exact(s, n):
    buf = b""
    while len(buf) < n:
        c = s.recv(n - len(buf))
        if not c:
            raise EOFError("connection closed")
        buf += c
    return buf


def ws_send(s, payload, op=2):
    mask = os.urandom(4)
    n = len(payload)
    hdr = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else bytes([0xFE]) + struct.pack(">H", n))
    s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def ws_recv(s):
    h = recv_exact(s, 2)
    op, n = h[0] & 0x0F, h[1] & 0x7F
    if n == 126:
        n = struct.unpack(">H", recv_exact(s, 2))[0]
    elif n == 127:
        n = struct.unpack(">Q", recv_exact(s, 8))[0]
    return op, recv_exact(s, n)


def connect(camera, token):
    raw = socket.create_connection((HOST, 443), timeout=10)
    s = ssl.create_default_context().wrap_socket(raw, server_hostname=HOST)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall(("GET /focus/cameras/%s/user_connect HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n"
               "Authorization: Bearer %s\r\n\r\n" % (camera, HOST, key, token)).encode())
    head = b""
    while b"\r\n\r\n" not in head:
        c = s.recv(1024)
        if not c:
            break
        head += c
    status = head.split(b"\r\n")[0].decode(errors="replace")
    if " 101 " not in status:
        s.close()
        return None, status
    return s, status


def request(s, req_id, req_type, body):
    """Send one request, return the matching Response as a field dict."""
    ws_send(s, num(1, 1) + sub(2, num(1, req_id) + num(2, req_type) + body))
    s.settimeout(20)
    end = time.time() + 20
    while time.time() < end:
        op, data = ws_recv(s)
        if op == 8:
            raise RuntimeError("server closed the connection")
        if op != 2:
            continue
        msg = parse(data)
        if msg.get(1) == 2 and 3 in msg:
            r = parse(msg[3])
            if r.get(1) == req_id:
                if r.get(3) != 200:
                    raise RuntimeError("camera answered %s %s" % (r.get(3), r.get(4, b"").decode(errors="replace")))
                return r
    raise RuntimeError("no answer from the camera")


# --- session ----------------------------------------------------------------
def refresh(sess):
    body = json.dumps({"refresh_token": sess["refreshToken"]}).encode()
    req = urllib.request.Request("https://%s/tokens/refresh" % HOST, body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.load(r)
    sess["authToken"], sess["refreshToken"] = d["access_token"], d["refresh_token"]
    sess["authTime"] = time.strftime("%Y-%m-%dT%H:%M:%S") + time.strftime("%z")[:3] + ":" + time.strftime("%z")[3:]
    st = os.stat(SESSION)
    tmp = SESSION + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(sess, f)
    os.chown(tmp, st.st_uid, st.st_gid)
    os.replace(tmp, SESSION)


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else "state"
    if action not in ("state", "on", "off"):
        sys.exit("usage: camera.py state|on|off")
    sess = json.load(open(SESSION))
    camera = os.environ.get("CAMERA_UID") or sess["babies"][0]["camera_uid"]
    s, status = connect(camera, sess["authToken"])
    if s is None:                       # token expired: renew once and retry
        try:
            refresh(sess)
        except urllib.error.HTTPError as e:
            sys.exit("sign-in expired (%s); run the bridge's sign-in script again" % e.code)
        s, status = connect(camera, sess["authToken"])
        if s is None:
            sys.exit("could not connect: " + status)
    try:
        if action != "state":
            # Settings.sleepMode (field 11): true = camera off
            request(s, 1, PUT_SETTINGS, sub(5, num(11, 1 if action == "off" else 0)))
        r = request(s, 2, GET_SETTINGS, sub(6, num(1, 1)))
        asleep = parse(r.get(6, b"")).get(11, 0)
        print("off" if asleep else "on")
    finally:
        try:
            ws_send(s, b"", op=8)
        except Exception:
            pass
        s.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, KeyError, ValueError) as e:
        sys.exit("error: %s" % e)
