#!/usr/bin/env python3
"""Anonymize a DIO HomeBox API dump in place using a JSON mapping.

The HomeBox returns three kinds of payloads:
  - Plain JSON objects (`getrooms`, `getscenelist`, ...): we walk the tree
    and substitute strings according to the mapping.
  - RAW-encoded tables (`getalldev`): a header schema followed by pipe-
    separated rows. We do raw substring substitution because the format
    is positional and we want to keep the schema intact.
  - JSON whose `data` field is itself a JSON string containing a RAW
    table: handled transparently (parse JSON-in-JSON when needed).

Mapping schema (JSON):

    {
        "room_names":   { "Real_Room_Name":  "Generic_Room_Name", ... },
        "device_ids":   { "REAL10HEXID01":   "AABBCC0001",        ... },
        "device_names": { "Real Device Name":"Generic Device Name", ... },
        "scene_names":  { "My-Scene":        "Demo Scene 1",      ... }
    }

Usage:
    python anonymize.py --mapping mapping.json --input raw.json --output safe.json
    python anonymize.py --mapping mapping.json -i raw.json -o -      # stdout

The script is deterministic and idempotent: running it twice produces
the same output. It refuses to overwrite an existing output unless
`--force` is given.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def load_mapping(path: Path) -> dict[str, dict[str, str]]:
    with path.open(encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise SystemExit("mapping file must be a JSON object")
    out: dict[str, dict[str, str]] = {}
    for key in ("room_names", "device_ids", "device_names", "scene_names"):
        section = raw.get(key, {}) or {}
        if not isinstance(section, dict):
            raise SystemExit(f"mapping[{key}] must be an object")
        out[key] = {str(k): str(v) for k, v in section.items()}
    return out


def all_substitutions(mapping: dict[str, dict[str, str]]) -> list[tuple[str, str]]:
    """Flatten every from/to pair, sorted by longest source first.

    Sorting by length prevents short substrings from chewing into longer
    ones (e.g. mapping "Cuisine" before "Cuisine_Sud" would corrupt the
    longer name).
    """
    pairs: list[tuple[str, str]] = []
    for section in mapping.values():
        pairs.extend(section.items())
    pairs.sort(key=lambda kv: -len(kv[0]))
    return pairs


def substitute_string(text: str, pairs: list[tuple[str, str]]) -> str:
    out = text
    for src, dst in pairs:
        if src and src in out:
            out = out.replace(src, dst)
    return out


def walk(node: Any, pairs: list[tuple[str, str]]) -> Any:
    if isinstance(node, str):
        return substitute_string(node, pairs)
    if isinstance(node, list):
        return [walk(item, pairs) for item in node]
    if isinstance(node, dict):
        return {k: walk(v, pairs) for k, v in node.items()}
    return node


def anonymize_payload(payload: Any, pairs: list[tuple[str, str]]) -> Any:
    """Anonymize a parsed JSON tree.

    Some HomeBox endpoints (notably `getalldev`) put a RAW-encoded table
    inside a string field. We detect those by the `RAW$` prefix and
    apply substring substitution to the whole value (the schema header
    stays intact because its tokens are reserved words like `int`,
    `string`, `encodedstring`).
    """
    if isinstance(payload, dict):
        return {
            key: anonymize_payload(value, pairs)
            for key, value in payload.items()
        }
    if isinstance(payload, list):
        return [anonymize_payload(item, pairs) for item in payload]
    if isinstance(payload, str):
        if payload.startswith("RAW$"):
            return substitute_string(payload, pairs)
        return substitute_string(payload, pairs)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Anonymize a DIO HomeBox API dump.")
    parser.add_argument("--mapping", "-m", required=True, type=Path, help="JSON mapping file")
    parser.add_argument("--input",   "-i", required=True, type=Path, help="Input JSON dump")
    parser.add_argument("--output",  "-o", required=True, help="Output JSON path or '-' for stdout")
    parser.add_argument("--force",   "-f", action="store_true", help="Overwrite existing output")
    args = parser.parse_args()

    mapping = load_mapping(args.mapping)
    pairs = all_substitutions(mapping)

    with args.input.open(encoding="utf-8") as fh:
        payload = json.load(fh)

    safe = anonymize_payload(payload, pairs)
    rendered = json.dumps(safe, indent=2, ensure_ascii=False)

    if args.output == "-":
        sys.stdout.write(rendered + "\n")
        return 0

    out_path = Path(args.output)
    if out_path.exists() and not args.force:
        raise SystemExit(f"refusing to overwrite {out_path} (use --force)")
    out_path.write_text(rendered + "\n", encoding="utf-8")
    print(f"wrote {out_path} ({len(pairs)} substitution rules applied)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
