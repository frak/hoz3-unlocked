# Live test: running the hub against our server

The cutover runbook: the hub stops talking to Hozelock and talks to us instead.
The server runs **on the Pi, on port 80**, and the hub sits on its own network
segment behind the Pi so nothing else is affected.

```
hub —— [eth1] Pi —— [eth0] router
              │
              └── dnsmasq: hoz3.com → the Pi
                  hozelock-server on :80
```

Two things to know before starting:

- **The Hozelock phone app stops being useful.** It reports what the hub tells
  *Hozelock*, and the hub will be talking to us. Expected, and reversible.
- **Use demo mode throughout**, via `demo_mode: true` in `config.yaml`. The tap
  controller polls the hub every 20 minutes normally, 1 minute in demo mode.
  Unlike the app's demo mode this does **not** expire — the server asserts it on
  every heartbeat — so turn it off in config when you are done or it runs the
  controller's batteries down indefinitely.

Work through the steps in order. Each ends with something to check before moving on.

Four things are unproven in software and only this run can settle them. Steps 10,
11 and 12 were confirmed against the hardware on 11 November 2026 on the Pi rig,
and again on 30 December in the deployed shape — container behind a reverse proxy,
DNS override on the LAN, no in-path device ([server.md](server.md)). The table
stands as what to check and what a failure would mean.

| step | what it proves | what a failure means |
|---|---|---|
| 5 | the generated card renders against real entities | HA's MQTT integration, or an entity id mismatch |
| 10 | the hub accepts a **computed** checksum, at generations never captured | the algorithm does not generalise — fall back to `restrict_generations: true` |
| 11 | a command reaches the tap through the flag bytes | the bridge, the API, or the flag offsets |
| 12 | the **programme epoch**, the one value inferred rather than proven | a consistent offset is a fixable constant, not a broken design |

---

## 1. Install what the Pi needs

```bash
sudo apt update
sudo apt install -y dnsmasq iptables mosquitto-clients
curl -LsSf https://astral.sh/uv/install.sh | sh
```

`mosquitto-clients` is the CLI tools only — the broker stays where it is.
`iptables` is not installed by default on Debian 13; the routing script needs it.

**Check:** `uv --version`, `dnsmasq --version` and `iptables --version` all respond.

---

## 2. Get the code onto the Pi

```bash
git clone <your-repo> hozelock
cd hozelock/server
uv sync
```

`uv` fetches Python 3.14 itself, so the Pi's system Python does not matter.

**Check:** `uv run python -V` prints `Python 3.14.x`.

---

## 3. Configure

Copy the example and edit it — `config.yaml` is untracked, so your
credentials and coordinates stay out of the repo:

```bash
cp server/config.example.yaml server/config.yaml
```

```yaml
hub_id: ge7si1
port: 80

site:
  latitude: 51.5          # your actual coordinates - sunrise/sunset depend on them
  longitude: -0.1
  timezone: Europe/London

restrict_generations: false   # both checksums are computed; see docs/checksum.md

active_schedule: Summer       # a key of the file, not of the last schedule below
schedules:
  - name: Summer
    events:
      - at: sunrise
        duration_min: 45
      - at: sunset
        duration_min: 60
  - name: Away
    events: []

mqtt:
  host: 192.168.1.6       # your Mosquitto container
  port: 1883
  username: xxxx
  password: xxxx
```

`hub_id` is **not** the ID the app shows — it is the one the hub puts in its URL
path. Get it from the capture:

```bash
grep -o '/notify/[^/]*/' ../data/captures/hb.tsv | sort -u
```

Getting this wrong means every request 404s and the hub never gets an answer. The
server logs `hub id mismatch` if it happens.

**Check:** `hub_id` matches that output, and the coordinates are yours rather than
the placeholder London ones.

---

## 4. Start the server and prove it works locally

Install it as a service so it survives a closed terminal and comes back after a reboot.
Running it in the foreground is the easiest way to lose an evening to "the hub cannot
connect" when the real answer is that the terminal closed.

```bash
sudo cp hozelock-server.service /etc/systemd/system/
sudoedit /etc/systemd/system/hozelock-server.service   # check User= and the paths
sudo systemctl daemon-reload
sudo systemctl enable --now hozelock-server
```

Follow the log in its own terminal — you want this for the rest of the test:

```bash
journalctl -u hozelock-server -f
```

`AmbientCapabilities=CAP_NET_BIND_SERVICE` lets it bind port 80 without running as
root.

```bash
curl "http://localhost/notify/ge7si1/tap/0/?hb=AgEIG-IAAgAAAACUhAUAAAi9AAAIvUlC"
```

**Check:** `sudo ss -lntp | grep :80` shows it listening, the curl returns
`<html>...#!hb=AF...` — a long base64 blob ending in `.` — and the log shows a
`tap/0 fetch` line.

If port 80 is empty nothing else here works: the hub gets a DHCP lease, fails to reach
anything, and restarts its network every 45 seconds.

---

## 5. Prove the MQTT side works

```bash
mosquitto_sub -h 192.168.1.6 -u xxxx -P xxxx -v -t 'homeassistant/+/hozelock/#' -t 'hozelock/#'
```

**Check:** a retained `.../config` message per entity and
`hozelock/hozelock/available` reading `online`. In Home Assistant a device called
**Hozelock Cloud Controller** appears with six entities: watering, next watering,
last hub contact, active schedule, the enable switch, and the two buttons. Then
generate the card and paste it into a Manual card:

```bash
uv run python -m hozelock.dashboard config.yaml
```

If the topics are there but HA shows nothing, the problem is HA's MQTT
integration, not the server.

Leave this subscription running — it is the clearest view of what the server is doing.

---

## 6. Stop the old capture rig

The bridge services conflict with the routing setup and must go first.

```bash
sudo systemctl disable --now hozelock-capture.service hozelock-bridge.service
sudo ip link del br0
```

Stopping a `oneshot` unit does not undo its work, hence the explicit `br0` delete.

**Check:** `ip link show br0` reports "does not exist". `eth0` will have **no
IPv4 address** at this point and that is correct — the bridge script flushed it
and left it `managed no`, so NetworkManager is not running DHCP on it. Step 7
hands it back. To confirm the cable and DHCP now rather than inside the routing
step:

```bash
sudo nmcli device set eth0 managed yes
sudo nmcli device connect eth0
ip -4 addr show eth0        # now 192.168.1.x
```

`Device "eth0" does not exist` is the one answer that is a real problem — that
means the interface is named something else.

---

## 7. Rewire and route

Physically: hub into the Pi's USB NIC (`eth1`), Pi's onboard NIC (`eth0`) to the
router. Same cabling as the capture bridge.

```bash
cd ~/hozelock
sudo ./capture/hozelock-route.sh eth0 eth1 local
```

This gives the hub its own subnet with the Pi as gateway and resolver, NATs it out
to the LAN, and points `hoz3.com` at the Pi.

**Check:** the script prints `hoz3.com -> 10.0.9.1:80 -> 10.0.9.1:80` and exits 0.

`eth0 has no IPv4 address` means the 20-second wait for DHCP ran out: the cable
to the router, or NetworkManager having no profile for `eth0`. The script sets it
`managed yes` itself, so this is not the bridge's doing.

---

## 8. Start capturing

Worth recording — this is the run you will want to look back at when something behaves
oddly.

```bash
sudo mkdir -p /var/captures
sudo tcpdump -i eth1 -s 0 -U -w /var/captures/livetest-%Y%m%d-%H%M%S.pcap \
  -G 3600 'port 80 or port 53' &
```

**Check:** a `livetest-*.pcap` file appears and grows.

---

## 9. Cut over

**Power-cycle the hub.**

This matters more than it looks. A freshly booted hub reports `held=0000`, so whatever
generation we serve differs from what it holds and it fetches immediately. Cut over
without rebooting and the hub still holds a generation from the real service —
`0x0914` or higher, above ours — and it may sit there doing nothing, looking exactly
like a protocol failure.

---

## 10. Confirm the hub accepted us

Watch the server log. Within a minute or two of the hub booting:

```
heartbeat: state=idle held=None generation=08bd     ← hub found us
tap/0 fetch: generation=08bd pending=0              ← hub collected the programme
heartbeat: state=idle held=2237 generation=08bd     ← hub is holding our programme
```

**Check:** `held` settles at our generation (2237 decimal = `0x08bd`). That is the
hub telling us it accepted the blob.

If it fetches `tap/0` over and over and `held` never settles, it is rejecting what
we send. The hub does validate both checksums, so that is the first thing to
suspect — but they are computed rather than replayed now, and
`uv run python test_checksum.py` will say whether the algorithm still reproduces
every captured sample.

---

## 11. Test manual watering

**Wait for the tap controller first.** Every heartbeat logs the hub's link bytes,
and after a power cycle they read flat for up to half an hour:

```
heartbeat: state=idle held=2243 generation=08c3 link=02 00 00 (no controller!)
heartbeat: state=idle held=2243 generation=08c3 link=95 83 04
```

A flat `xx 00 00` means the controller is not in radio contact, so no command can
reach the tap however healthy the rest looks — the hub still accepts programmes
and confirms generations exactly as normal. The controller reacquires on its own
~16-20 minute poll, because it only learns demo mode exists once it has talked to
the hub again. In the capture these gaps ran 1.3 to 27 minutes and every one
recovered untouched (`hb.tsv`, and `19:46 hub power-cycled` in `events.log`).

Across the whole corpus, all 33 waterings happened on a fluctuating field and not
one on a flat one. If it is still flat after about 30 minutes, suspect the
controller's batteries or its distance from the hub rather than anything here.

Then, with the hub in demo mode:

```bash
mosquitto_pub -h 192.168.1.6 -u xxxx -P xxxx -t hozelock/hozelock/water_now/set -m PRESS
```

**Check:** the tap opens and the server log shows `state=manual`. The capture
puts this 14 seconds after the flag goes out — two heartbeats — so if `state` is
still `idle` after four or five, it is not slowness. Check the link bytes first. Then stop it:

```bash
mosquitto_pub -h 192.168.1.6 -u xxxx -P xxxx -t hozelock/hozelock/stop/set -m PRESS
```

Do this via MQTT before trying the Home Assistant button: it separates "the server
works" from "the HA integration works", so a failure tells you which half to look at.

A manual run is a fixed **60 seconds** and ends on its own (timed 11 Nov 2026).
The log keeps the watering bit set for up to ~2 minutes afterwards because the
controller reports in on its 1-minute poll, so trust the tap. Send the stop
anyway, within that minute: offset 213 is a separate code path from offset 212
and this is the only thing that exercises it.

The [control API](api.md) is a third way in, and the one that still works when the
broker is down:

```bash
curl -X POST -H 'Content-Type: application/json' localhost/api/water
curl localhost/api/state
```

---

## 12. Test a scheduled watering

Set a schedule a few minutes ahead in `config.yaml`, restart the server, and wait.
`config.yaml` is the only place schedules live, so this is also the test that an
edit-and-restart reaches the hub at all.

**Use a multiple of 5 minutes.** Gaps are whole 5-minute units measured from the
Saturday 22:55 origin, so every encodable time ends in 0 or 5 and anything else
rounds up to the next one. A 21:04 event waters at 21:05, and an unexplained
minute of offset is the last thing you want while measuring the epoch.

```yaml
active_schedule: Test
schedules:
  - name: Test
    events:
      - at: "18:30"
        duration_min: 2
```

**A `tap/0 fetch` must appear within seconds of the restart.** Without one the hub
is still running the programme from before and the edit has not applied — the
generation resets to the same value on every start, so a hub already holding it
sees no change. The server bumps once on first contact to force the fetch; if you
see neither the fetch nor `hub already holds ... so bumping`, the edit is not
live and waiting is pointless.

A schedule that cannot be encoded is logged as an error at startup rather than
discovered on the hub's fetch path, so check the first few log lines too.

**Check:** the tap opens at 18:30, and the log shows `state=scheduled` rather than
`manual`.

This is the only step that tests the **programme epoch**. It was inferred from the
captures rather than proven until 11 November 2026, when a 21:05 event watered at
21:05 — so the constant in `state.py` is right. A consistent offset from the
intended time would mean it had drifted, and it is a one-line fix rather than a
broken design.

Before you walk away: put `active_schedule` back to your real schedule, set
`demo_mode: false`, and restart.

---

## Rollback

**Keep the evidence first.** The journal is the only record of what the hub did, and
it cannot be reproduced once the rig is gone:

```bash
journalctl -u hozelock-server --since "<when you started>" > livetest-$(date +%Y%m%d).log
cp /var/captures/livetest-*.pcap <somewhere off the Pi>
```

Four of this protocol's findings — the watering bitfield, the controller-presence
bytes, the 60-second manual default and the edge-triggered flags — came from a log
like that rather than from the original captures.

Unplug the hub from the Pi and connect it back to the router; it returns to the real
service, which exists until April 2027. **Power-cycle it** so it reports `held=0000`
and collects from the real service at once rather than when it next notices a
generation change. Demo mode needs no undoing: the real service drives that flag, so
the controller goes back to its 20-minute poll on its own.

To undo the Pi's side as well:

```bash
sudo rm /etc/dnsmasq.d/hozelock.conf
sudo systemctl restart dnsmasq
```

---

## If something does not work

| symptom | most likely cause |
|---|---|
| hub never appears in the log | DNS — check `hoz3.com` resolves to `10.0.9.1` from the hub's segment |
| hub appears but never fetches `tap/0` | cut over without a power cycle (step 9) |
| `tap/0` fetched repeatedly, `held` never settles | hub is rejecting the blob — run `test_checksum.py` |
| tap opens and never closes | send Stop; a manual run should self-close after 60s |
| hub healthy but nothing waters | link bytes flat (`xx 00 00`) — no controller in radio contact |
| watering fires at a consistent offset | programme epoch is wrong — see step 12 |
| entities missing in HA, topics present | HA's MQTT integration, not the server |
| hub gets a DHCP lease then loops every ~45s | nothing listening on port 80 — check the service is running |
| server exits on start | port 80 already in use |
