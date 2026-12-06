# Nanit camera on a Google Nest display, streamed locally

How I got a Nanit baby camera onto a Google Nest display and the Google Home app with video that stays on my own network: full 1080p, a few seconds from tap to picture, clean audio, and no session that switches itself off.

It runs on a Synology NAS, but nothing here is Synology-specific except a couple of paths. Any always-on Linux box with Docker will do.

> Unofficial. Not affiliated with or endorsed by Nanit or Google. It relies on a community-built bridge and on behaviour Nanit could change at any time.

## Why

What I ran into with Nanit's own smart-display integration:

1. It required the paid plan.
2. The picture quality was very low, even on a fast internet connection.
3. The video was relayed through a server in the cloud instead of going straight across the house, so it was far worse than the Nanit app on a phone or tablet on the same Wi-Fi, and the delay was much too long for watching an infant.
4. The stream turned itself off after 7 to 10 minutes.

What I wanted: unlimited streaming on the LAN, at the camera's real quality, on the display that is already in the kitchen.

## How it works

```mermaid
flowchart LR
    cam[Nanit camera] -- "RTMP video, on the LAN" --> bridge[Nanit bridge<br/>container]
    bridge --> scrypted[Scrypted<br/>container]
    scrypted -- WebRTC --> hub[Nest display /<br/>Google Home app]
    bridge -. "sign-in and 'start streaming' request" .-> cloud[(Nanit cloud)]
```

- **Nanit bridge** ([indiefan/home_assistant_nanit](https://github.com/indiefan/home_assistant_nanit), Docker image `indiefan/nanit`) signs in to Nanit the way the phone app does and asks the camera to push its video to an address on your LAN. The camera then sends RTMP straight to the bridge.
- **Scrypted** ([scrypted.app](https://www.scrypted.app)) reads that RTMP stream and serves it to Google Home over WebRTC.
- **Nanit's cloud is still used for sign-in and for the "start streaming" request.** The video itself never leaves the house.

### Do I need Home Assistant?

No. The bridge project has "home_assistant" in its name, but it is just a program that produces an RTMP stream. Home Assistant is not in this path at all.

I did try Home Assistant on its own first. Casting its camera stream to the Nest display failed for me (`LOAD_FAILED`), and that route uses HLS, which adds many seconds of delay even when it works. Scrypted's WebRTC path is what made it fast.

### What is the minimum?

Two containers: the bridge and Scrypted. Nothing else can speak Nanit's protocol, and something has to turn RTMP into what Google Home accepts.

The third piece in this repo, a small Python listener, is optional but I recommend it. See [Option B](#option-b-on-demand-recommended).

## What you need

- A Nanit camera and account, on the same LAN as the machine running this.
- An always-on machine with Docker (mine: Synology DS416play, DSM 7.2, Container Manager).
- Scrypted with these plugins: **FFmpeg Camera**, **Rebroadcast**, **WebRTC**, **Google Home**, and **Scrypted Cloud** (the Google Home plugin needs it to link your account).
- For Option B: Python 3.7 or newer on the host. DSM 7 already has it.

Throughout, `192.168.1.10` stands for the LAN address of that machine. Use yours.

## Setup

### 1. Sign the bridge in to Nanit

The image ships a script that asks for your Nanit email, password and the emailed code, then writes `session.json`:

```bash
mkdir -p /volume1/docker/nanit
docker run --rm -it -v /volume1/docker/nanit:/data \
  --entrypoint /app/scripts/init-nanit.sh indiefan/nanit:1.3.5
```

Type the code with the quotes, for example `"0123"`, or a leading zero gets dropped.

`session.json` holds a login token for your Nanit account. Keep the folder readable by root only and never commit it anywhere.

### 2. Run the bridge

Pick one.

#### Option A: always on (simplest)

```bash
docker run -d --name nanit --restart unless-stopped \
  --cap-drop ALL --security-opt no-new-privileges \
  -p 192.168.1.10:1936:1936 \
  -e NANIT_RTMP_ADDR=192.168.1.10:1936 \
  -v /volume1/docker/nanit:/data \
  indiefan/nanit:1.3.5
```

The port in `NANIT_RTMP_ADDR` is both the address the camera is told to send to and the port the bridge listens on inside the container, so publish the same port number on both sides.

Check the log:

```bash
docker logs nanit
```

You want to see `Local streaming successfully requested` followed by `New stream publisher connected baby_uid=XXXXXXXX`. Note the `baby_uid`; the stream address is `rtmp://192.168.1.10:1936/local/XXXXXXXX`.

Two drawbacks, which are why Option B exists:

- The bridge holds one of the camera's app connections all day. The camera limits how many devices can be connected at once, so with the bridge always on you have one fewer for phones.
- The bridge asks the camera to stream once, when it starts. If the camera is switched off in the Nanit app and back on, the camera does not resume by itself and the bridge has to be restarted.

#### Option B: on demand (recommended)

A small listener sits in front of the bridge. The bridge program only runs while somebody is watching, so nothing is connected to Nanit the rest of the time, and every new viewer triggers a fresh request to the camera.

Run the container so that it idles instead of starting the bridge:

```bash
docker run -d --name nanit --restart unless-stopped \
  --cap-drop ALL --security-opt no-new-privileges \
  -p 192.168.1.10:1937:1937 \
  -e NANIT_RTMP_ADDR=192.168.1.10:1937 \
  -v /volume1/docker/nanit:/data \
  --entrypoint /bin/sleep indiefan/nanit:1.3.5 infinity
```

Install the listener ([`ondemand.py`](ondemand.py)) and its service ([`nanit-ondemand.service`](nanit-ondemand.service)). Edit `LISTEN_IP` and the paths in the service file first.

```bash
cp ondemand.py /volume1/docker/nanit/ondemand.py
cp nanit-ondemand.service /usr/local/lib/systemd/system/nanit-ondemand.service
systemctl daemon-reload
systemctl enable --now nanit-ondemand
```

(On a regular Linux distribution the unit goes in `/etc/systemd/system/` and the Docker service is `docker.service`.)

What it does:

- Listens on port 1936. Viewers connect there, exactly as in Option A.
- On the first viewer it starts the bridge program inside the idle container with `docker exec`, waits for the camera to start sending, then passes the viewer through to port 1937.
- Three minutes after the last viewer leaves, it stops the bridge program. That closes the connection to Nanit and frees the app slot.
- If the camera does not answer, it backs off (one minute, doubling up to ten) instead of hammering Nanit.
- It writes a plain-language log to `ondemand.log`: who asked, how long the camera took, refusals, shutdowns.

To find your `baby_uid` with this option, run the bridge by hand once and stop it with Ctrl-C:

```bash
docker exec nanit /app/bin/nanit
```

### 3. Add the camera to Scrypted

1. In the **FFmpeg Camera** plugin, add a new camera.
2. Set **FFmpeg Input Stream Arguments** to:

   ```
   -analyzeduration 1000000 -re -i rtmp://192.168.1.10:1936/local/XXXXXXXX -max_delay 0
   ```

3. Under **Streams**, switch **Prebuffer** off for this camera if you use Option B. Prebuffering keeps the stream open permanently, which defeats the on-demand design.
4. Enable the **Google Home** extension for the camera, then tell Google to "sync my devices". The camera appears in the Google Home app and on Nest displays.

Why those arguments matter:

| Argument | What it fixes |
|---|---|
| `-max_delay 0` | **Choppy audio.** Without it, Scrypted's internal relay bundles several audio frames into one packet, the next stage rejects them (`Invalid AU size`), and about a quarter of the audio is silently dropped. It has to come after the URL. |
| `-analyzeduration 1000000` | **Slow start.** Limits ffmpeg's up-front stream analysis to one second. It took 4.4 s by default and 1.5 s with this. |
| `-re` | Releases packets on their timestamps instead of in the Wi-Fi-sized clumps the camera delivers. Optional; it made video delivery more even. |

### 4. Optional: turn the camera on and off without the Nanit app

[`camera.py`](camera.py) flips the same on/off switch as the Nanit app (the camera calls it sleep mode). It reuses the bridge's `session.json`, needs only Python 3, and renews the sign-in token itself when it has expired.

```bash
cp camera.py /volume1/docker/nanit/camera.py
python3 /volume1/docker/nanit/camera.py state   # prints on or off
python3 /volume1/docker/nanit/camera.py on
python3 /volume1/docker/nanit/camera.py off
```

With Option B, the listener also serves this on `127.0.0.1:1938` (local only) when `camera.py` sits next to it: `GET /camera` returns `on` or `off`, and `POST /camera` with the body `on` or `off` switches it. Home Assistant on the same machine can use that as a switch, and share the switch with Google Home or Alexa:

```yaml
switch:
  - platform: rest
    name: Crib Camera
    unique_id: nanit_crib_camera_power
    resource: http://127.0.0.1:1938/camera
    body_on: "on"
    body_off: "off"
    is_on_template: "{{ value == 'on' }}"
    timeout: 30
    scan_interval: 300
```

The state is read from the camera at most once every four minutes, so a change made in the Nanit app can take a few minutes to show up in Home Assistant. This is the one place Home Assistant is useful in this setup; the video path still does not need it.

## Results

Measured on my network with a browser as the viewer (it receives the same WebRTC stream as the display):

| | Before tuning | After |
|---|---|---|
| Audio that the receiver had to fill in | about 25% | 0 |
| Cold start, tap to picture (bridge not running) | 16 s | 3.7 s |
| Warm start, tap to picture | 6.9 s | 2.4 s |
| Camera sending video after the request | 5–6 s | under 2 s |

The stream is the camera's own 1920x1080 at 10 frames per second with AAC audio.

## Limits and things to know

- **App connections are limited.** With the Nanit app open on several devices the camera refuses the bridge (`Number of Mobile App connections above limit`). With the app open on a phone and a laptop, the bridge still got in and all three streamed at once. I did not find the exact limit. Every Google Home viewer shares the bridge's single connection, so extra displays do not count against it.
- **Camera switched off in the app.** The camera stays on Wi-Fi, accepts the request and sends nothing. The listener logs this as "camera sent no video" and retries later. [Step 4](#4-optional-turn-the-camera-on-and-off-without-the-nanit-app) adds a switch for this.
- **Nanit's cloud must be reachable** to start a stream. Once the video is flowing it is LAN only.
- **Scrypted re-encodes for Google viewers.** For Google Home it converts the video (to 960 pixels wide in my case) and the audio to Opus per viewer. That used roughly a third of one core on a low-end Celeron.
- **Alexa is untested.** Scrypted has an Alexa plugin and the camera side would be identical, but I have only run this with Google Home.
- **Tested versions:** `indiefan/nanit:1.3.5`, Scrypted 0.147, DSM 7.2.2, a Nest Hub Max and the Google Home phone app, December 2026.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Bridge logs `Local streaming successfully requested`, then nothing | Camera is switched off in the Nanit app, or it cannot reach the address and port in `NANIT_RTMP_ADDR`. |
| `Forbidden: Number of Mobile App connections above limit` | Too many devices have the Nanit app open. Close it on all but one. |
| Picture is fine, audio drops out | `-max_delay 0` is missing, or it is placed before the `-i` URL. |
| First tap on the display times out, second works | Cold start is too slow. Check that the `-analyzeduration` argument is in place and that prebuffer is not fighting the listener. |
| Viewer connects to the listener and gets nothing | Port mapping. The container must publish the same port that `NANIT_RTMP_ADDR` names. |
| Bridge cannot sign in | `session.json` is missing or expired. Run the sign-in step again. |

## Credits

- [indiefan/home_assistant_nanit](https://github.com/indiefan/home_assistant_nanit) for the bridge that makes any of this possible.
- [Scrypted](https://www.scrypted.app) for the WebRTC path to Google Home.

## License

[MIT](LICENSE)
