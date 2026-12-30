"""Replay real captured hub requests at the server and check what comes back.

Run with the venv interpreter: ./.venv/bin/python test_server.py
"""
import re
import sys
from pathlib import Path
import threading
import urllib.request
from datetime import datetime

import yaml

from hozelock import __main__ as main_mod
from hozelock import codec, schedule, server
from hozelock import state as state_mod

DATA = Path(__file__).resolve().parents[1] / 'data'

PORT = 18080
HUB = 'ge7si1'
REAL_TAP_URI = '/notify/ge7si1/tap/0/?hb=AgEIG-IAAgAAAACUhAUAAAi9AAAIvUlC'


def captured_requests(path=DATA / 'captures' / 'hb.tsv', limit=200):
    """Real request URIs the hub sent, both endpoints."""
    out = []
    for line in open(path):
        f = line.rstrip('\n').split('\t')
        f += [''] * (4 - len(f))
        if not f[0] or not f[1].startswith('192.168.') or '/notify/' not in f[2]:
            continue
        out.append(f[2])
        if len(out) >= limit:
            break
    return out


def check(name, got, want):
    if got == want:
        print(f'  PASS  {name}')
        return True
    print(f'  FAIL  {name}\n        got  {got!r}\n        want {want!r}')
    return False


def headers_for(port, path):
    try:
        return urllib.request.urlopen(f'http://127.0.0.1:{port}{path}', timeout=5).headers
    except urllib.error.HTTPError as e:
        return e.headers


def cors_count(headers):
    return len([k for k in headers.keys() if k.lower().startswith('access-control')])


def check_cors(st):
    """No route may carry Access-Control-*.

    The hub was served without them on 1 Sep 2026 and behaved identically, so
    they are gone -- and re-adding them would put `Allow-Origin: *` in front of
    the control API. Every route is asserted because this fails open.
    """
    ok = True
    httpd = server.serve(st, host='127.0.0.1', port=0)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        for label, path in (('heartbeat', f'/notify/{HUB}/'),
                            ('tap/0', f'/notify/{HUB}/tap/0/'),
                            ('404', '/nope'),
                            ('api path', '/api/state')):
            ok &= check(f'{label} carries no CORS headers',
                        cors_count(headers_for(port, path)), 0)
        for label, path in (('heartbeat', f'/notify/{HUB}/'),
                            ('tap/0', f'/notify/{HUB}/tap/0/')):
            ok &= check(f'hub {label} keeps the captured HSTS header',
                        'Strict-Transport-Security' in headers_for(port, path), True)
    finally:
        httpd.shutdown()
        httpd.server_close()
    return ok


def main():
    st = state_mod.HubState(
        hub_id=HUB,
        site=schedule.Site(latitude=51.5, longitude=-0.1),
        events=[schedule.Event('06:00', 30), schedule.Event('21:00', 45)])
    httpd = server.serve(st, host='127.0.0.1', port=PORT)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    ok = True

    try:
        reqs = captured_requests()
        heartbeats = [r for r in reqs if '/tap/' not in r]
        taps = [r for r in reqs if '/tap/' in r]
        print(f'replaying {len(heartbeats)} heartbeats and {len(taps)} tap fetches')

        bad = 0
        for uri in heartbeats:
            body = urllib.request.urlopen(
                f'http://127.0.0.1:{PORT}{uri}', timeout=5).read().decode('latin1')
            blob = codec.unwrap(body)
            if blob is None or len(blob) != codec.HEARTBEAT_LEN:
                bad += 1
        ok &= check('every heartbeat gets a well-formed 24-byte reply', bad, 0)

        body = urllib.request.urlopen(
            f'http://127.0.0.1:{PORT}' + REAL_TAP_URI,
            timeout=5).read().decode('latin1')
        blob = codec.unwrap(body)
        ok &= check('tap fetch returns 218 bytes', len(blob), codec.SCHEDULE_LEN)
        lead, chain = codec.decode_schedule(blob)
        ok &= check('programme satisfies the cycle invariant',
                    lead + sum(g for _, g in chain), codec.CYCLE_UNITS)
        ok &= check('durations are the configured ones',
                    sorted({d for d, _ in chain}), [30, 45])

        ok &= check('framing carries the trailing dot', body.endswith('.</p></body></html>'), True)
        ok &= check('sentinel present', '#!hb=' in body, True)

        # The hub acts only when the generation moves, so a command must bump it.
        before = st.generation
        st.water_now()
        ok &= check('water_now bumps the generation', st.generation, before + 1)
        blob = codec.unwrap(urllib.request.urlopen(
            f'http://127.0.0.1:{PORT}/notify/{HUB}/tap/0/', timeout=5).read().decode('latin1'))
        ok &= check('water_now sets flag offset 212', blob[211:216].hex(' '),
                    '00 01 00 00 00')
        st.stop_watering()
        blob = codec.unwrap(urllib.request.urlopen(
            f'http://127.0.0.1:{PORT}/notify/{HUB}/tap/0/', timeout=5).read().decode('latin1'))
        ok &= check('stop sets flag offset 213', blob[211:216].hex(' '),
                    '00 00 01 00 00')

        st.set_enabled(False)
        blob = codec.unwrap(urllib.request.urlopen(
            f'http://127.0.0.1:{PORT}/notify/{HUB}/tap/0/', timeout=5).read().decode('latin1'))
        ok &= check('disabling collapses the programme', blob[:4].hex(' '), '00 00 00 cc')

        # An emptied schedule is hand-written two ways, and `events:` with
        # nothing after it parses as None rather than [].
        for text in ('events: []', 'events:'):
            cfg = yaml.safe_load(f'schedules:\n  - name: Winter\n    {text}\n')
            scheds = main_mod.schedules_from_config(cfg)
            ok &= check(f'{text!r} gives an empty schedule', scheds[0].events, [])
        st.set_enabled(True)

        code = 0
        try:
            urllib.request.urlopen(f'http://127.0.0.1:{PORT}/notify/wronghub/', timeout=5)
        except urllib.error.HTTPError as e:
            code = e.code
        ok &= check('unknown hub id is rejected', code, 404)

        st.observe(codec.b64_decode('AgEIG-IAAgEQAAAAAgAAAAAIwAAAAAjA'))
        ok &= check('watering state parsed from a real request', st.watering, 'manual')

        # Stopping a watering the hub has already collected is ordinary use;
        # confirmation lags collection by a poll, so it must not warn.
        import logging
        records = []
        handler = logging.Handler()
        handler.emit = records.append
        state_mod.log.addHandler(handler)
        warnings = lambda: [r for r in records
                            if r.levelno >= logging.WARNING]  # noqa: E731

        st.pending = state_mod.CMD_NONE
        st.water_now()
        st.generation_held = st.generation       # the hub fetched it
        st.stop_watering()
        ok &= check('stop after a collected water does not warn', warnings(), [])

        records.clear()
        st.pending = state_mod.CMD_NONE
        st.water_now()                           # held now lags the bump
        st.stop_watering()
        ok &= check('  but replacing an uncollected one does', len(warnings()), 1)
        state_mod.log.removeHandler(handler)

        # A restart resets the generation, so a hub already holding that value
        # would never re-fetch and an edited config.yaml would not apply.
        fresh = state_mod.HubState(
            HUB, schedule.Site(latitude=51.5, longitude=-0.1),
            [schedule.Event('06:00', 30)])
        req = bytearray(codec.b64_decode('AgEIG-IAAgEQAAAAAgAAAAAIwAAAAAjA'))
        req[16], req[17] = fresh.generation >> 8, fresh.generation & 0xff
        req[20], req[21] = req[16], req[17]
        req = bytes(req)
        fresh.observe(req)
        ok &= check('first contact with a matching generation forces a re-fetch',
                    fresh.generation != fresh.generation_held, True)
        before = fresh.generation
        fresh.observe(req)
        ok &= check('  and only once', fresh.generation, before)

        # A zero checksum is what the real service never sends, and the hub may
        # discard the response entirely if we get it wrong.
        from hozelock import checksums, heartbeat_checksum as hb, state as sm
        body = urllib.request.urlopen(
            f'http://127.0.0.1:{PORT}/notify/{HUB}/', timeout=5).read().decode('latin1')
        blob = codec.unwrap(body)
        ok &= check('heartbeat carries the computed checksum',
                    (blob[22] << 8) | blob[23],
                    hb.checksum(st.flag, st.generation))
        ok &= check('the solved algorithm reproduces every captured pair',
                    all(hb.checksum(f, g) == c
                        for (f, g), c in checksums.CHECKSUMS.items()), True)
        # The point of solving it: an uncaptured generation now gets a checksum
        # too, so the server is no longer capped at the table's 30/45 values.
        st.generation = 0x4321
        blob = codec.unwrap(urllib.request.urlopen(
            f'http://127.0.0.1:{PORT}/notify/{HUB}/', timeout=5).read().decode('latin1'))
        ok &= check('an uncaptured generation still gets its checksum',
                    (blob[22] << 8) | blob[23], hb.checksum(st.flag, 0x4321))
        demo = sm.HubState('x', schedule.Site(51.5, -0.1), [], demo_mode=True)
        ok &= check('demo mode sets flag 0x10', demo.heartbeat_response()[5], 0x10)
        ok &= check('the demo flag changes the checksum',
                    hb.checksum(0x10, 0x0900) != hb.checksum(0x00, 0x0900), True)

        ok &= check_cors(st)
    finally:
        httpd.shutdown()
        httpd.server_close()

    print('\nOK' if ok else '\nFAILURES')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
