#!/usr/bin/env python3
"""
Parse the raw EasyLink/DIO HomeBox API dumps captured from /cgi-bin/api.cgi
and produce a normalized, joined view (devices x rooms x scenes).

Inputs (auto-discovered, latest timestamp wins):
    <dump_dir>/getalldev_<stamp>.json
    <dump_dir>/getrooms_<stamp>.json
    <dump_dir>/getscenelist_<stamp>.json
    <dump_dir>/getscene_sid<sid>_<stamp>.json   (optional, per scene)
    <dump_dir>/webappinit_<stamp>.json          (optional, for limits)

Outputs:
    <out_dir>/homebox-state.json        machine-readable normalized state
    <out_dir>/homebox-state-summary.txt  human-readable tree per room

This is read-only on the API: it only consumes saved JSON dumps.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# EasyLink string encoding (mirror of EDS._codetable in easylink.js).
# Their UI substitutes a few printable chars with sentinel tokens so the
# pipe/comma-delimited RAW payload stays unambiguous. We reverse that here.
# ---------------------------------------------------------------------------
_CODE_TABLE: dict[str, str] = {
    "_": " ",
    "[at]": "@",
    "[eq]": "=",
    "[sep]": ",",
}


def decode_easylink_string(value: str) -> str:
    """Reverse EDS.encodeString from easylink.js."""
    result = value
    for token, char in _CODE_TABLE.items():
        result = result.replace(token, char)
    return result


# ---------------------------------------------------------------------------
# Device model / type / action lookup tables, transcribed from device.js
# (RfCMD, DeviceModel/Names). Keep the names identical to the JS code to
# avoid translation drift between the two sources of truth.
# ---------------------------------------------------------------------------
DEVICE_MODEL_BY_ID: dict[int, str] = {
    1: "EMITRBTN", 2: "MIC-DIMM", 3: "PLGONOFF", 4: "PLG-DIMM",
    5: "RGB-DIMM", 6: "MICONOFF", 7: "M-SENSOR", 8: "T-SENSOR",
    9: "D-SENSOR", 10: "TDSENSOR", 11: "EDS_LIGHTING", 12: "EDS_PILOT",
    13: "EDS_SHUTTER", 14: "EDS_THERMOSTAT", 15: "EDS_HEATER",
    16: "EMR-2000", 17: "EMV--400", 18: "EDR---D4", 19: "EDR---B4",
    20: "EMSD300A", 21: "EMSD-300", 22: "EASYLINK", 23: "EMM--230",
    24: "EMM--100", 27: "EMR-1000", 36: "MINI_SHUTTER",
    37: "MINI_GATE", 38: "MINI_DIMMER2",
    64: "DIO_SWITCH", 65: "DIO_DIMMER", 66: "DIO_SHUTTER",
    67: "DIO_TRANSMITTER", 132: "JXD_SHUTTER",
}

# Pretty labels we surface in the summary (subset of EDS._DEVMODELS labels).
DEVICE_MODEL_LABEL: dict[int, str] = {
    64: "DIO 433 On/Off Switch",
    65: "DIO 433 Dimmer",
    66: "DIO 433 Shutter",
    67: "DIO Transmitter",
}

# RF action codes from RfCMD in device.js.
RF_ACTION_NAME: dict[int, str] = {
    0: "NULL", 1: "ON", 2: "OFF", 3: "TOGGLE",
    4: "DIM", 5: "DIM_UP", 6: "DIM_DOWN", 7: "DIM_A", 8: "DIM_STOP",
    9: "SHUTTER_OPEN", 10: "SHUTTER_CLOSE", 11: "SHUTTER_STOP",
    12: "RGB", 13: "RGB_C", 14: "RGB_PLUS",
    15: "OPEN_SLOW", 16: "SET_SHORT", 17: "SET_5S", 18: "SET_10S",
    19: "CLOSE_SLOW", 20: "DIM_STOP2", 21: "SET_LONG_UP",
    22: "STUDY", 23: "DEL_BUTTON", 24: "DEL_ALL",
    25: "DOOR_CLOSE", 26: "DOOR_OPEN", 29: "SET_TARGET_TEMP",
    31: "BROADCAST_QUERY", 32: "QUERY_STATUS", 33: "REPORT_STATUS",
    96: "TH_MODE_OFF", 97: "TH_MODE_HOLIDAY", 98: "TH_MODE_ECO",
    99: "TH_MODE_COMFORT", 100: "TH_MODE_AUTO",
    241: "DIM_TO_10", 242: "DIM_TO_20", 243: "DIM_TO_30",
    244: "DIM_TO_40", 245: "DIM_TO_50", 246: "DIM_TO_60",
    247: "DIM_TO_70", 248: "DIM_TO_80", 249: "DIM_TO_90",
    250: "DIM_TO_100",
}


# ---------------------------------------------------------------------------
# RAW format parser. Schema header lives in the payload itself:
#   "RAW$col1:type1,col2:type2,...|val1,val2,...|val1,val2,...|"
# Trailing "|" is optional. Empty rows must be skipped.
# ---------------------------------------------------------------------------
_RAW_PREFIX = "RAW$"

_TYPE_CONVERTERS: dict[str, Any] = {
    "int": lambda v: int(v) if v != "" else None,
    "string": lambda v: v,
    "encodedstring": decode_easylink_string,
}


@dataclass
class RawSchemaColumn:
    name: str
    type: str

    def convert(self, value: str) -> Any:
        converter = _TYPE_CONVERTERS.get(self.type)
        if converter is None:
            raise ValueError(f"unsupported RAW column type: {self.type!r}")
        return converter(value)


def parse_raw_payload(payload: str) -> list[dict[str, Any]]:
    """Decode a 'RAW$header|row|row|...' string into a list of dicts."""
    if not payload.startswith(_RAW_PREFIX):
        raise ValueError(f"payload missing {_RAW_PREFIX!r} prefix")

    body = payload[len(_RAW_PREFIX):].rstrip("|")
    sections = body.split("|")
    if not sections:
        return []

    header_section = sections[0]
    columns: list[RawSchemaColumn] = []
    for col_spec in header_section.split(","):
        if ":" not in col_spec:
            raise ValueError(f"bad RAW header column: {col_spec!r}")
        col_name, col_type = col_spec.split(":", 1)
        columns.append(RawSchemaColumn(name=col_name, type=col_type))

    rows: list[dict[str, Any]] = []
    for row_section in sections[1:]:
        if row_section == "":
            continue
        values = row_section.split(",")
        if len(values) != len(columns):
            raise ValueError(
                f"row column count mismatch: got {len(values)} expected {len(columns)} "
                f"in row {row_section!r}"
            )
        rows.append({col.name: col.convert(val) for col, val in zip(columns, values)})

    return rows


# ---------------------------------------------------------------------------
# Dump discovery. Filenames look like: getalldev_20260627T160918Z.json
# ---------------------------------------------------------------------------
_STAMP_RE = re.compile(r"^(?P<base>[a-z]+(?:_sid\d+)?)_(?P<stamp>\d{8}T\d{6}Z)\.json$")


@dataclass
class DumpIndex:
    stamp: str
    paths: dict[str, Path] = field(default_factory=dict)


def discover_dumps(dump_dir: Path) -> DumpIndex:
    """Find the most recent dump set sharing a common timestamp."""
    candidates: dict[str, dict[str, Path]] = {}
    for entry in dump_dir.glob("*.json"):
        match = _STAMP_RE.match(entry.name)
        if match is None:
            continue
        stamp = match.group("stamp")
        base = match.group("base")
        candidates.setdefault(stamp, {})[base] = entry

    if not candidates:
        raise FileNotFoundError(f"no dumps matching <base>_<stamp>.json found in {dump_dir}")

    latest_stamp = max(candidates.keys())
    return DumpIndex(stamp=latest_stamp, paths=candidates[latest_stamp])


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------
def normalize(index: DumpIndex) -> dict[str, Any]:
    """Build a single joined view from all available dumps."""

    rooms_by_rid: dict[int, dict[str, Any]] = {}
    rooms_path = index.paths.get("getrooms")
    if rooms_path is not None:
        rooms_payload = _load_json(rooms_path)
        for room in rooms_payload["data"].get("rooms", []):
            rooms_by_rid[int(room["rid"])] = {
                "rid": int(room["rid"]),
                "name": decode_easylink_string(room["name"]),
                "order": int(room.get("order", 0)),
                "devices": [],
            }

    devices: list[dict[str, Any]] = []
    devices_path = index.paths.get("getalldev")
    if devices_path is not None:
        devices_payload = _load_json(devices_path)
        raw = devices_payload["data"]["devices"]
        for row in parse_raw_payload(raw):
            model_id = row.get("model")
            device = {
                "id": row["id"],
                "rid": row["rid"],
                "model_id": model_id,
                "model_code": DEVICE_MODEL_BY_ID.get(model_id, f"UNKNOWN({model_id})"),
                "model_label": DEVICE_MODEL_LABEL.get(model_id),
                "type": row.get("type"),
                "order": row.get("order"),
                "battery_voltage": row.get("btv"),
                "firmware_version": row.get("fwv"),
                "name": row["name"],
                "raw": row,
            }
            devices.append(device)
            room = rooms_by_rid.get(int(row["rid"]))
            if room is not None:
                room["devices"].append(device["id"])

    scenes: list[dict[str, Any]] = []
    scene_list_path = index.paths.get("getscenelist")
    if scene_list_path is not None:
        scene_list_payload = _load_json(scene_list_path)
        for scene in scene_list_payload["data"].get("scenes", []):
            sid = int(scene["sid"])
            scene_entry: dict[str, Any] = {
                "sid": sid,
                "name": decode_easylink_string(scene["name"]),
                "enabled": bool(scene.get("en", 0)),
                "actions": [],
            }
            detail_path = index.paths.get(f"getscene_sid{sid}")
            if detail_path is not None:
                detail_payload = _load_json(detail_path)
                scene_detail = detail_payload["data"]["scene"]
                scene_entry.update({
                    "schedule_days_mask": scene_detail.get("day"),
                    "schedule_hour": scene_detail.get("hr"),
                    "schedule_minute": scene_detail.get("mt"),
                })
                for action in detail_payload["data"].get("actions", []):
                    action_code = int(action["action"])
                    scene_entry["actions"].append({
                        "devid": action["devid"],
                        "action_id": action_code,
                        "action_name": RF_ACTION_NAME.get(action_code, f"UNKNOWN({action_code})"),
                        "data": action.get("data", ""),
                    })
            scenes.append(scene_entry)

    webappinit: dict[str, Any] | None = None
    webappinit_path = index.paths.get("webappinit")
    if webappinit_path is not None:
        webappinit = _load_json(webappinit_path).get("data")

    return {
        "source_stamp_utc": index.stamp,
        "homebox": webappinit,
        "rooms": sorted(rooms_by_rid.values(), key=lambda r: r["rid"]),
        "devices": devices,
        "scenes": scenes,
    }


# ---------------------------------------------------------------------------
# Summary rendering
# ---------------------------------------------------------------------------
def render_summary(state: dict[str, Any]) -> str:
    lines: list[str] = []
    homebox = state.get("homebox") or {}
    lines.append("=== HomeBox ===")
    lines.append(f"  firmware version : {homebox.get('version')}")
    lines.append(f"  build date       : {homebox.get('builddate')}")
    lines.append(f"  product model    : {homebox.get('productmodel')}")
    limits = homebox.get("limits") or {}
    if limits:
        lines.append(f"  limits           : {limits}")
    lines.append(f"  dump stamp (UTC) : {state['source_stamp_utc']}")
    lines.append("")

    devices_by_id: dict[str, dict[str, Any]] = {d["id"]: d for d in state["devices"]}
    orphan_devices = [d for d in state["devices"] if not any(d["id"] in r["devices"] for r in state["rooms"])]

    lines.append(f"=== Rooms ({len(state['rooms'])}) and devices ({len(state['devices'])}) ===")
    for room in state["rooms"]:
        lines.append(f"\n  [{room['rid']:>2}] {room['name']}  ({len(room['devices'])} devices)")
        for devid in room["devices"]:
            d = devices_by_id[devid]
            label = d["model_label"] or d["model_code"]
            lines.append(f"      - {d['id']}  {label:<24}  {d['name']}")

    if orphan_devices:
        lines.append("\n  [--] Orphan devices (no matching room)")
        for d in orphan_devices:
            label = d["model_label"] or d["model_code"]
            lines.append(f"      - {d['id']}  {label:<24}  rid={d['rid']}  {d['name']}")

    lines.append("")
    lines.append(f"=== Scenes ({len(state['scenes'])}) ===")
    for scene in state["scenes"]:
        status = "ON " if scene["enabled"] else "OFF"
        sched_parts: list[str] = []
        if scene.get("schedule_days_mask") is not None:
            sched_parts.append(f"day_mask={scene['schedule_days_mask']}")
        if scene.get("schedule_hour") is not None and scene["schedule_hour"] != 99:
            sched_parts.append(f"hr={scene['schedule_hour']:02d}:{scene['schedule_minute']:02d}")
        schedule_repr = " ".join(sched_parts) if sched_parts else "manual"
        lines.append(f"\n  [sid={scene['sid']:>2}] {status} {scene['name']:<28}  {schedule_repr}")
        for act in scene["actions"]:
            target = devices_by_id.get(act["devid"], {}).get("name", "?")
            data_repr = f" data={act['data']!r}" if act["data"] else ""
            lines.append(f"      -> {act['action_name']:<14} on {act['devid']}  ({target}){data_repr}")

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def validate(state: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    limits = (state.get("homebox") or {}).get("limits") or {}

    n_rooms = len(state["rooms"])
    n_devices = len(state["devices"])
    n_scenes = len(state["scenes"])

    max_rooms = limits.get("MAX_ROOMS")
    max_devices = limits.get("MAX_DEVICES")
    max_scenes = limits.get("MAX_SCENES")

    if max_rooms is not None and n_rooms > max_rooms:
        issues.append(f"rooms count {n_rooms} > limit {max_rooms}")
    if max_devices is not None and n_devices > max_devices:
        issues.append(f"devices count {n_devices} > limit {max_devices}")
    if max_scenes is not None and n_scenes > max_scenes:
        issues.append(f"scenes count {n_scenes} > limit {max_scenes}")

    seen_ids: set[str] = set()
    for d in state["devices"]:
        if d["id"] in seen_ids:
            issues.append(f"duplicate device id: {d['id']}")
        seen_ids.add(d["id"])

    known_rids = {r["rid"] for r in state["rooms"]}
    for d in state["devices"]:
        if d["rid"] not in known_rids:
            issues.append(f"device {d['id']} ({d['name']}) references unknown room rid={d['rid']}")

    for s in state["scenes"]:
        for act in s["actions"]:
            if act["devid"] not in seen_ids:
                issues.append(f"scene sid={s['sid']} ({s['name']}) references unknown device {act['devid']}")

    return issues


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dump-dir", type=Path, required=True,
                        help="directory containing the *.json dumps from /cgi-bin/api.cgi")
    parser.add_argument("--out-dir", type=Path, required=True,
                        help="directory to write homebox-state.json + summary")
    parser.add_argument("--quiet", action="store_true", help="suppress info logs")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    log = logging.getLogger("parse_homebox")

    if not args.dump_dir.is_dir():
        log.error("dump dir does not exist: %s", args.dump_dir)
        return 2

    args.out_dir.mkdir(parents=True, exist_ok=True)

    index = discover_dumps(args.dump_dir)
    log.info("using dump stamp %s (%d files)", index.stamp, len(index.paths))

    state = normalize(index)
    issues = validate(state)
    for issue in issues:
        log.warning("validation: %s", issue)

    json_path = args.out_dir / "homebox-state.json"
    summary_path = args.out_dir / "homebox-state-summary.txt"

    json_path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    summary_path.write_text(render_summary(state), encoding="utf-8")

    log.info("wrote %s (%d devices, %d rooms, %d scenes)",
             json_path, len(state["devices"]), len(state["rooms"]), len(state["scenes"]))
    log.info("wrote %s", summary_path)

    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
