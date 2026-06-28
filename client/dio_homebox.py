#!/usr/bin/env python3
"""Standalone Python client for the DIO HomeBox 1208A REST API.

Tested against firmware 2.4.3 (Nov 16 2018) but the API contract is the
same on every 1208A box. Standard library only (urllib + json), so it
drops into any environment without dependencies.

The HomeBox exposes an unauthenticated REST API at /cgi-bin/api.cgi.
All endpoints are POST form-encoded with a 'do' parameter naming the
function. Responses are JSON: {data: {...}, error: int, message: str}.

Authoritative endpoints (discovered by reverse-engineering /js/*.js):
  - webappinit            : firmware / product info
  - getrooms              : room list
  - getalldev             : device list (RAW-encoded table)
  - getscenelist / getscene(sid)
  - getcamlist / getlinklist / getthermallist
  - getdevstatus(devid)   : current state of a device
  - refreshdevstatus(devid) : ask gateway to re-poll device
  - sendcmd(devid, cmd, data?) : direct device command
  - triggerdev(id, type)  : simulate remote-control trigger
  - playscene(sid)        : run a pre-built scene
  - getconfig(item) / setconfig(...)

Action / cmd codes (decoded from scene actions on a real box):
  light:   1 = ON,  2 = OFF
  shutter: 9 = OPEN, 10 = CLOSE, 11 = STOP

Usage:
    from dio_homebox import DioHomeBox, enrich_devices
    api = DioHomeBox(gateway='http://192.168.1.50')   # your box IP
    info = api.webappinit()
    devices = enrich_devices(api.devices(), api.rooms())
"""
from __future__ import annotations
import json
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_GATEWAY = 'http://homebox.local'
API_PATH = '/cgi-bin/api.cgi'

ACTION_LIGHT_ON = 1
ACTION_LIGHT_OFF = 2
ACTION_SHUTTER_OPEN = 9
ACTION_SHUTTER_CLOSE = 10
ACTION_SHUTTER_STOP = 11

TYPE_TO_KIND = {
    'DIO1111A': 'switch',
    'DIO1101A': 'dimmer',
    'DIO1132A': 'shutter',
}


class DioApiError(RuntimeError):
    pass


class DioHomeBox:
    def __init__(self, gateway: str = DEFAULT_GATEWAY, timeout: float = 5.0):
        self.gateway = gateway.rstrip('/')
        self.timeout = timeout

    def _call(self, fn: str, **params: Any) -> dict:
        body = urllib.parse.urlencode({'do': fn, **params}).encode()
        req = urllib.request.Request(self.gateway + API_PATH, data=body, method='POST')
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            raw = r.read()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise DioApiError(f'invalid JSON from {fn}: {raw!r}') from exc
        if payload.get('error', 0) != 0:
            raise DioApiError(f'{fn} -> {payload}')
        return payload.get('data') or {}

    def webappinit(self) -> dict:
        return self._call('webappinit')

    def rooms(self) -> list[dict]:
        return self._call('getrooms').get('rooms') or []

    def scenes(self) -> list[dict]:
        return self._call('getscenelist').get('scenes') or []

    def scene(self, sid: int) -> dict:
        return self._call('getscene', sid=sid)

    def thermal(self) -> dict:
        return self._call('getthermallist')

    def devices(self) -> list[dict]:
        raw = self._call('getalldev').get('devices') or ''
        return _parse_raw_table(raw)

    def status(self, devid: str) -> dict:
        return self._call('getdevstatus', devid=devid)

    def refresh(self, devid: str) -> dict:
        return self._call('refreshdevstatus', devid=devid)

    def send_cmd(self, devid: str, cmd: int, data: str = '') -> dict:
        return self._call('sendcmd', devid=devid, cmd=cmd, data=data)

    def light_on(self, devid: str) -> dict:
        return self.send_cmd(devid, ACTION_LIGHT_ON)

    def light_off(self, devid: str) -> dict:
        return self.send_cmd(devid, ACTION_LIGHT_OFF)

    def shutter_open(self, devid: str) -> dict:
        return self.send_cmd(devid, ACTION_SHUTTER_OPEN)

    def shutter_close(self, devid: str) -> dict:
        return self.send_cmd(devid, ACTION_SHUTTER_CLOSE)

    def shutter_stop(self, devid: str) -> dict:
        return self.send_cmd(devid, ACTION_SHUTTER_STOP)

    def play_scene(self, sid: int) -> dict:
        return self._call('playscene', sid=sid)


def _parse_raw_table(raw: str) -> list[dict]:
    if not raw.startswith('RAW$'):
        raise DioApiError(f'unexpected raw table: {raw[:60]!r}')
    parts = raw[4:].split('|')
    cols = [c.split(':') for c in parts[0].split(',')]
    rows: list[dict] = []
    for chunk in parts[1:]:
        if not chunk:
            continue
        values = chunk.split(',')
        if len(values) != len(cols):
            continue
        row: dict = {}
        for (name, typ), value in zip(cols, values):
            row[name] = int(value) if typ == 'int' else value
        rows.append(row)
    return rows


def enrich_devices(devices: list[dict], rooms: list[dict]) -> list[dict]:
    by_rid = {r['rid']: r['name'] for r in rooms}
    enriched = []
    for d in devices:
        d2 = dict(d)
        d2['room_name'] = by_rid.get(d.get('rid'), '?')
        d2['kind'] = TYPE_TO_KIND.get(d.get('type'), d.get('type'))
        enriched.append(d2)
    return enriched


if __name__ == '__main__':
    api = DioHomeBox()
    info = api.webappinit()
    rooms = api.rooms()
    devices = enrich_devices(api.devices(), rooms)
    scenes = api.scenes()
    print(json.dumps({
        'gateway': info,
        'rooms_count': len(rooms),
        'devices_count': len(devices),
        'scenes_count': len(scenes),
    }, indent=2, ensure_ascii=False))
