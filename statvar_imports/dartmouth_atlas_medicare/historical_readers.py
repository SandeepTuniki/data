# Copyright 2027 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Streaming readers for historical Dartmouth Atlas TFRecord and text MCF files.

Decodes resolved StatVarObservation records from gzip or plain TFRecords
containing serialized datacommons.proto.MCFOptimizedGraph messages, as well as
fallback text MCF files, using only the Python standard library.
"""

from collections.abc import Iterator
import gzip
from pathlib import Path
import struct


def iter_svobs_from_file(local_path: Path) -> Iterator[dict[str, object]]:
    """Dispatches local_path to the TFRecord or text MCF streaming parser."""
    if ".tfrecord" in local_path.name:
        yield from iter_svobs_from_tfrecord(local_path)
    else:
        yield from iter_svobs_from_mcf(local_path)


def iter_svobs_from_mcf(mcf_path: Path) -> Iterator[dict[str, object]]:
    """Streams StatVarObservation nodes from a text MCF file in O(1) memory."""
    node: dict[str, object] = {}

    def _is_svobs(cur: dict[str, object]) -> bool:
        return "StatVarObservation" in str(cur.get("typeOf", ""))

    with mcf_path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                if _is_svobs(node):
                    yield node
                node = {}
                continue
            if ":" not in line:
                continue
            key, val = line.split(":", 1)
            key = key.strip()
            val = val.strip()
            if key == "Node":
                if _is_svobs(node):
                    yield node
                node = {}
            node[key] = val
    if _is_svobs(node):
        yield node


def iter_svobs_from_tfrecord(
        tfrecord_path: Path) -> Iterator[dict[str, object]]:
    """Streams StatVarObservation dicts from an MCFOptimizedGraph TFRecord."""
    for payload in iter_tfrecord_payloads(tfrecord_path):
        for fnum, wtype, raw in _iter_proto_fields(payload):
            # MCFOptimizedGraph.sv_obs_series = 1
            if fnum == 1 and wtype == 2:
                yield from _decode_sv_obs_series(raw)


def iter_tfrecord_payloads(tfrecord_path: Path) -> Iterator[memoryview]:
    """Streams raw record payloads from a plain or gzip-compressed TFRecord."""
    with tfrecord_path.open("rb") as raw_fh:
        magic = raw_fh.read(2)
    is_gzip = tfrecord_path.name.endswith(".gz") or magic == b"\x1f\x8b"
    opener = gzip.open if is_gzip else open
    with opener(tfrecord_path, "rb") as fh:
        while True:
            header = fh.read(12)
            if not header:
                break
            if len(header) < 12:
                raise RuntimeError(
                    f"Truncated TFRecord header in {tfrecord_path}")
            rec_len, _crc_len = struct.unpack("<QI", header)
            body = fh.read(rec_len + 4)
            if len(body) < rec_len + 4:
                raise RuntimeError(
                    f"Truncated TFRecord payload in {tfrecord_path}")
            yield memoryview(body)[:rec_len]


def _decode_sv_obs_series(
        series_bytes: memoryview) -> Iterator[dict[str, object]]:
    """Yields SVObs dicts from datacommons.proto.MCFStatVarObsSeries."""
    about = ""
    variable = ""
    period = ""
    obs_entries: list[memoryview] = []

    for fnum, wtype, raw in _iter_proto_fields(series_bytes):
        if wtype != 2:
            continue
        if fnum == 1:  # Key key = 1
            for kfnum, kwtype, kraw in _iter_proto_fields(raw):
                if kwtype != 2:
                    continue
                if kfnum == 1:
                    about = bytes(kraw).decode("utf-8", errors="replace")
                elif kfnum == 2:
                    variable = bytes(kraw).decode("utf-8", errors="replace")
                elif kfnum == 4:
                    period = bytes(kraw).decode("utf-8", errors="replace")
        elif fnum == 2:  # repeated StatVarObs sv_obs_list = 2
            obs_entries.append(raw)

    for obs_raw in obs_entries:
        date_str = ""
        num_val: float | None = None
        text_val: str | None = None
        extra_pvs: dict[str, str] = {}
        for ofnum, owtype, oraw in _iter_proto_fields(obs_raw):
            if ofnum == 1 and owtype == 2:  # string date = 1
                date_str = bytes(oraw).decode("utf-8", errors="replace")
            elif ofnum == 2 and owtype == 1:  # double number = 2
                num_val = struct.unpack("<d", oraw)[0]
            elif ofnum == 3 and owtype == 2:  # string text = 3
                text_val = bytes(oraw).decode("utf-8", errors="replace")
            elif ofnum == 4 and owtype == 2:  # MCFGraph.PropVals pvs = 4
                extra_pvs = _decode_prop_vals(oraw)

        node: dict[str, object] = {
            "typeOf": "StatVarObservation",
            "observationAbout": about,
            "variableMeasured": variable,
            "observationDate": date_str,
            "observationPeriod": period,
        }
        if extra_pvs:
            node.update(extra_pvs)
        if num_val is not None:
            node["_number_value"] = num_val
        elif text_val is not None:
            node["value"] = text_val
        yield node


def _decode_prop_vals(prop_vals_bytes: memoryview) -> dict[str, str]:
    """Decodes datacommons.proto.MCFGraph.PropVals into dict[prop, val]."""
    pvs: dict[str, str] = {}
    for fnum, wtype, entry_raw in _iter_proto_fields(prop_vals_bytes):
        if fnum != 1 or wtype != 2:  # map<string, Vals> pv = 1
            continue
        prop_key = ""
        prop_val = ""
        for mfnum, mwtype, mraw in _iter_proto_fields(entry_raw):
            if mfnum == 1 and mwtype == 2:
                prop_key = bytes(mraw).decode("utf-8", errors="replace")
            elif mfnum == 2 and mwtype == 2:
                prop_val = _decode_vals_first_str(mraw)
        if prop_key:
            pvs[prop_key] = prop_val
    return pvs


def _decode_vals_first_str(vals_bytes: memoryview) -> str:
    """Extracts the first string value from datacommons.proto.MCFGraph.Vals."""
    for fnum, wtype, raw in _iter_proto_fields(vals_bytes):
        if wtype != 2:
            continue
        if fnum == 1:  # repeated string val = 1 (deprecated)
            return bytes(raw).decode("utf-8", errors="replace")
        if fnum == 2:  # repeated TypedVal typed_val = 2
            for tv_fnum, tv_wtype, tv_raw in _iter_proto_fields(raw):
                if tv_fnum == 2 and tv_wtype == 2:  # string val = 2
                    return bytes(tv_raw).decode("utf-8", errors="replace")
    return ""


def _iter_proto_fields(
        buf: bytes | memoryview) -> Iterator[tuple[int, int, int | memoryview]]:
    """Yields (field_number, wire_type, raw_value) from a protobuf message."""
    view = memoryview(buf)
    pos = 0
    end = len(view)
    while pos < end:
        tag, pos = _read_varint(view, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _read_varint(view, pos)
            yield field_num, wire_type, val
        elif wire_type == 1:
            if pos + 8 > end:
                raise ValueError("Truncated fixed64 field")
            yield field_num, wire_type, view[pos:pos + 8]
            pos += 8
        elif wire_type == 2:
            sub_len, pos = _read_varint(view, pos)
            if pos + sub_len > end:
                raise ValueError("Truncated length-delimited field")
            yield field_num, wire_type, view[pos:pos + sub_len]
            pos += sub_len
        elif wire_type == 5:
            if pos + 4 > end:
                raise ValueError("Truncated fixed32 field")
            yield field_num, wire_type, view[pos:pos + 4]
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type: {wire_type}")


def _read_varint(buf: memoryview, pos: int) -> tuple[int, int]:
    """Reads an unsigned base-128 varint from buf starting at pos."""
    result = 0
    shift = 0
    length = len(buf)
    while pos < length:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift >= 70:
            raise ValueError("Malformed protobuf varint")
    raise ValueError("Truncated protobuf varint")
