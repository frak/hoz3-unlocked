# Replacement server

Stands in for `hoz3.com` so the hub keeps working after Hozelock shut the service
down at the end of April 2027. Wire format: [protocol.md](protocol.md).

Schedules are configured in `config.yaml`. Home Assistant gets the status and
the two commands over MQTT discovery, with a [JSON API](api.md) alongside it that
keeps working when the broker does not. The Hozelock phone app is not supported
and will stop working when the real service dies.

Editing schedules from Home Assistant — a picker, per-event slots, and pause /
adjust overlays — was built and then cut back to this while the hardware side is
still being proven. It is tagged `ha-controls` if it is wanted again.

## Running

```bash
cp config.example.yaml config.yaml   # then edit it
docker compose up -d                 # serves port 80
```

Then point `hoz3.com` at it with a DNS override (below). The hub resolves through the
DHCP-supplied resolver, so no NAT interception and no in-path device is needed.

Locally, without a container:

```bash
cd server
uv sync
uv run hozelock-server config.yaml
```

Python 3.14, dependencies managed by `uv` via `pyproject.toml`.

### Timezone

`compose.yaml` sets `TZ=Europe/London`, and it has to match `site.timezone`. The server
works in **naive local time** throughout — `week_origin()`, `clock()` and
`schedule.resolve()` all use `datetime.now()` — so an unset `TZ` means the container
computes in UTC. That is invisible through a British winter and then moves every
watering an hour at the DST change. Check the zone itself rather than the clock, since
a wall-clock comparison cannot fail while GMT and UTC agree:

```bash
docker compose run --rm hozelock python -c "import time; print(time.tzname)"
# ('GMT', 'BST') is right; ('UTC', 'UTC') means TZ did not take
```

The host needs working NTP for the same reason: the server is the hub's only clock, so
host drift becomes watering drift.

### Deploying behind a reverse proxy

The hub hardcodes `hoz3.com:80`, so whatever address `hoz3.com` resolves to must answer
on port 80. If something else already owns 80, route by `Host` — the hub sends
`HTTP/1.1` with `Host: hoz3.com` ([protocol.md](protocol.md)) — and drop the `ports`
mapping from `compose.yaml` in favour of joining the proxy's network.

Three things that will otherwise bite:

- **No HTTP→HTTPS redirect for this host.** The hub will not follow a 301. In Caddy,
  write the scheme explicitly: a bare `hoz3.com` turns on automatic HTTPS, which both
  redirects the hub and tries to get a certificate for a domain you do not own. In
  nginx, give it a `server` block with no `return 301`. In Traefik, leave the redirect
  middleware off this router — if it is set on the entrypoint it applies ahead of
  routers, so verify rather than assume.
- **Restrict the route to LAN source addresses.** A proxy holding port 80 is often
  there for ACME HTTP-01, which means port 80 may be forwarded from the WAN — and
  `POST /api/water` has no authentication. The `Content-Type` requirement in
  [api.md](api.md) is a CSRF defence against browsers and stops `curl` not at all.
- **Nothing may touch the body or re-encode the query.** The response is
  sentinel-framed and its base64 padding is load-bearing; chunking or compressing it
  breaks the hub.

The deployed shape, with Caddy holding port 80 and the hozelock service in the same
compose project:

```caddyfile
(lan_only) {
	@external not remote_ip private_ranges
	respond @external 403
}

http://hoz3.com {
	import lan_only
	reverse_proxy hozelock:80
}
```

`private_ranges` is Caddy's shorthand for RFC1918 plus loopback, so this also admits
other containers on the box — including anything that can reach `/api/water`. Caddy
orders the terminating handlers (`respond`, `abort`, `error`) ahead of `reverse_proxy`,
so the guard applies despite being written first; `route { }` makes that explicit if
the ordering rules are not something you want to depend on.

```bash
curl -si -H 'Host: hoz3.com' "http://<box>/notify/<hub_id>/" | head -1
# want HTTP/1.1 200 OK, not 301
```

Test the allowlist from a real LAN machine, not from the box: a request originating on
the host can reach the proxy with a Docker gateway source address and be refused,
which says nothing about the hub. Widening the allowlist to the bridge subnet is the
wrong fix — if WAN traffic is ever SNAT'd it would land in the same range.

Worth comparing a full response through the proxy against one from the container
directly: `Content-Length` should survive, with no `Transfer-Encoding: chunked` and no
`Content-Encoding`. The server reports `Server: Apache` deliberately; most proxies
replace that, and the hub only scans for the `#!hb=` sentinel, so it is very likely
harmless — but it is an untested difference from what the hub saw from the real
service.

Anything calling the JSON API through such a proxy needs the `Host` header too
(`curl -H 'Host: hoz3.com' ...`), or should address the container directly.

### DNS

A host override on the router is enough and keeps the box out of the path for all
other DNS — look for "Local DNS", "DNS host names" or "static DNS", and point
`hoz3.com` at the box. Failing that, run dnsmasq alongside the server with
`address=/hoz3.com/<box>` plus an upstream `server=`, and set the router's
DHCP-advertised DNS to the box; the trade is that the box becomes the LAN's resolver.

```bash
dig +short hoz3.com         # the box
dig AAAA +short hoz3.com    # empty, or IPv6 gives the hub a route to the real service
dig +short example.com      # unchanged
```

Flush the router's DNS cache before power-cycling the hub, or it may hand out a cached
answer for the real service.

### What persists

**`config.yaml` only.** `HubState` keeps the active schedule, the enable switch and the
rest in memory, so anything changed through Home Assistant or the JSON API is undone by
a restart. That is deliberate — the hub is driven from a file under version control —
but it means a box reboot silently reverts a change made from the dashboard.

## Layout

| file | role |
|---|---|
| `hozelock/codec.py` | wire codec — framing, base64url, both blob types. Shared with `../capture/decode.py` so analysis and server cannot drift |
| `hozelock/schedule.py` | human schedule → 7-day interval chain, with solar resolution via `astral` |
| `hozelock/{schedule,heartbeat}_checksum.py` | the solved checksums — [checksum.md](checksum.md) |
| `hozelock/api.py` | the JSON control API — [api.md](api.md) |
| `hozelock/dashboard.py` | generates the Home Assistant card |
| `hozelock/programme.py` | prints what the hub will do, decoded from the blob we serve |
| `hozelock/state.py` | hub state and the generation counter |
| `hozelock/server.py` | the two HTTP endpoints |
| `hozelock/mqtt_bridge.py` | Home Assistant entities over MQTT discovery |
| `hozelock/__main__.py` | entry point, config, daily refresh |

## Schedules

Defined in `config.yaml` and read once at startup. Several named schedules can be
listed with one named in `active_schedule`; switching means editing that line and
restarting. **The hub never learns there is more than one** — it is handed the
active schedule's resolved 218-byte programme and nothing else, so there is no
limit on how many you define. The real ceiling is inside one schedule: 211 bytes
of chain at ~2 bytes a watering, so about 100 a week.

An event is a time (`HH:MM`, `sunrise` or `sunset`), a duration in minutes, and
optionally `offset_min` and `days`. Solar times are resolved for the site's
coordinates and re-resolved hourly as they drift.

Gaps between events are emitted at their true length. Until 11 Nov 2026 they were
clamped to 199 units (995 minutes) to avoid continuation bytes, which silently
dragged every event after the first one earlier: a once-daily schedule needs
288-unit gaps, so it lost 445 minutes per day, cascading through the week — a
20:45 event reached the hub as 15:05. Hozelock's own captured programmes carry
gaps up to 1547 units, so the clamp protected nothing. It costs 3 extra payload
bytes for the week around midsummer, against a 211-byte budget.

To see what the hub will actually do, rather than what the schedule says:

```bash
uv run python -m hozelock.programme config.yaml
```

That decodes the chain we serve and flags any firing more than a gap unit from
the time asked for. `next_watering` resolves the schedule directly and never
looks at the blob, so it cannot see an encoding fault — it reported 20:45 while
the hub held a programme that said 15:05.

Startup trial-builds and encodes the active schedule, and logs an error if it
cannot: `schedule_blob()` is on the hub's fetch path, where an unencodable
programme means the hub is served nothing and there is nobody watching.

## Home Assistant

Generate the card rather than copying it, so the entity ids cannot fall behind
the configured `node_id`:

```bash
uv run python -m hozelock.dashboard config.yaml
```

Paste it into a Manual card: watering, next watering, hub contact, which schedule
is running, the enable switch, and water/stop buttons. Core card types only —
nothing to install.

## How control actually works

There is no command channel. Everything hangs off the generation counter:

1. Something changes — a button in HA, or the daily solar refresh.
2. `state.bump()` advances the generation.
3. The hub's next heartbeat shows the server's generation ahead of its own.
4. The hub re-fetches `tap/0` and acts on what it finds.
5. It confirms by echoing the generation back, which clears any pending command.

Manual watering rides in the schedule blob's flag bytes: offset 212 starts, 213
stops. So "water now" is not a separate request — it is a flag on the next
programme the hub collects.

**Nothing happens without a bump.** Any new state that should reach the hub must
call `bump()`, or the hub will never come and look.

That includes starting up. The generation resets to the same first value on every
start, so a hub that already holds it sees no change and keeps running the
programme it has — an edited `config.yaml` would silently not apply. `observe()`
bumps once on first contact when the held generation matches ours, which costs
one re-fetch per restart and makes "edit and restart" mean what it says.

## Entities in Home Assistant

Published by discovery, so they appear without any YAML:

- `binary_sensor` — watering, with the trigger (manual/scheduled) as an attribute
- `sensor` — next watering, last hub contact, active schedule
- `button` — water now, stop
- `switch` — schedule enabled

The bridge also publishes an empty retained config for every entity the editable
version announced. Discovery configs are retained, so without that an install
upgraded from `ha-controls` would keep them forever as unavailable entities.

Every entity declares an `object_id`, so ids are stable (`sensor.hozelock_active_schedule`)
and survive renaming the device — without it Home Assistant derives them from the
device name and a rename silently breaks every card that names one.

Availability uses MQTT LWT, so HA marks them unavailable if the container dies. The
broker is not a dependency of watering: if it is down the server keeps answering the
hub, and reconnects when it returns.

## Testing

```bash
cd server
uv run python test_codec.py      # round-trips all 24 captured blobs byte-for-byte
uv run python test_schedule.py   # rebuilds a captured programme from a schedule
uv run python test_server.py     # replays ~200 real hub requests at the server
uv run python test_checksum.py   # both checksums against every captured sample
uv run python test_api.py        # routes, validation, and the two security controls
uv run python test_mqtt.py       # discovery payloads and command handling
uv run python test_dashboard.py  # the card only names entities that exist
```

The corpus in `../data/captures/hb-raw.tsv` is the ground truth, and it cannot be
regenerated after April 2027 — the tests are worth more than usual for that reason.

## Known limits

- ~~**The programme epoch is inferred.**~~ **Confirmed live 11 Nov 2026**: a
  21:05 event watered at 21:05. The epoch is the Saturday 22:55 origin in
  `state.py`, and nothing needs adjusting. Schedule times quantise to whole
  5-minute units from that origin, so every encodable time ends in 0 or 5 and
  anything else rounds — 21:04 becomes 21:05. Durations are not quantised: the
  same run closed at 21:08 for a 3-minute event, confirming the duration byte is
  honoured to the minute.
- **Manual watering runs for 60 seconds and ends by itself.** Timed at the tap on
  11 Nov 2026. No duration field exists in the blob, and the one captured sample
  was stopped by hand after 37 seconds, so this used to be recorded as unknown —
  the 60s is the controller's own default, which is why the app labelled its
  button "water now for 1 minute". In the log the watering bit stays set for up
  to ~2 minutes, because the controller only reports in on its 1-minute poll;
  trust the tap over the log. An unattended press is not an open tap.
- **The DST changeover day fires twice or not at all, for events between 01:00
  and 02:00 local.** The week clock and the programme are both computed in naive
  local time, which is what keeps a `20:45` event at 20:45 in BST and in GMT
  alike, and what makes a replayed captured blob still fire at its original
  wall-clock times. The cost is that in autumn the hub sees the week clock go
  back an hour (wall 01:30 is week-minute 155 twice over), so a watering in that
  hour runs again; in spring the hour does not exist and it is skipped. Nothing
  outside 01:00-02:00 is affected.

- **No battery or signal sensors.** Request bytes 11–13 report whether the controller
  is in contact (exposed as `controller_seen`), but their values are not decoded:
  bytes 11 and 12 look like `0x80 | payload`, byte 13 fluctuates 0–6. There is no
  ground truth to decode them against — the app shows no battery or signal reading
  (checked 30 Dec 2026) — so treat this as closed rather than pending. A flat field
  already gives the actionable signal: the controller has stopped talking.
