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
"""Direct unit tests for Dartmouth Atlas historical_readers streaming parsers."""

import gzip
import io
from pathlib import Path
import struct
import tempfile
import unittest

from statvar_imports.dartmouth_atlas_medicare import historical_readers


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _encode_varint_field(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(value)


def _encode_fixed64_field(field_num: int, value: float) -> bytes:
    return _encode_varint((field_num << 3) | 1) + struct.pack("<d", value)


def _encode_len_field(field_num: int, payload: bytes) -> bytes:
    return (_encode_varint((field_num << 3) | 2) +
            _encode_varint(len(payload)) + payload)


def _encode_fixed32_field(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 5) + struct.pack("<I", value)


def _encode_prop_vals(
    typed_pvs: dict[str, str] | None = None,
    deprecated_pvs: dict[str, str] | None = None,
) -> bytes:
    entries = bytearray()
    for key, val in (typed_pvs or {}).items():
        typed_val = _encode_len_field(2, val.encode("utf-8"))
        vals_msg = _encode_len_field(2, typed_val)
        entry = (_encode_len_field(1, key.encode("utf-8")) +
                 _encode_len_field(2, vals_msg))
        entries.extend(_encode_len_field(1, entry))
    for key, val in (deprecated_pvs or {}).items():
        vals_msg = _encode_len_field(1, val.encode("utf-8"))
        entry = (_encode_len_field(1, key.encode("utf-8")) +
                 _encode_len_field(2, vals_msg))
        entries.extend(_encode_len_field(1, entry))
    return bytes(entries)


def _build_tfrecord_bytes(
    records: list[bytes],
    crc_len: int = 0xDEADBEEF,
    crc_data: int = 0xCAFEBABE,
) -> bytes:
    buf = io.BytesIO()
    for rec in records:
        buf.write(struct.pack("<QI", len(rec), crc_len))
        buf.write(rec)
        buf.write(struct.pack("<I", crc_data))
    return buf.getvalue()


class IterTfrecordPayloadsTest(unittest.TestCase):
    """Tests plain, gzipped, magic-byte gzip, CRC, and truncation handling."""

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_path = Path(self._tmpdir.name)

    def test_reads_plain_tfrecord_and_ignores_crc_values(self):
        path = self.tmp_path / "records.tfrecord"
        raw = _build_tfrecord_bytes(
            [b"alpha", b"", b"beta-payload"],
            crc_len=0x12345678,
            crc_data=0x9ABCDEF0,
        )
        path.write_bytes(raw)

        payloads = [
            bytes(p) for p in historical_readers.iter_tfrecord_payloads(path)
        ]

        self.assertEqual(payloads, [b"alpha", b"", b"beta-payload"])

    def test_reads_gzipped_tfrecord_by_extension_and_by_magic_bytes(self):
        raw = _build_tfrecord_bytes([b"one", b"two"])
        gz_bytes = gzip.compress(raw)

        with_gz_ext = self.tmp_path / "shard.tfrecord-00000-of-00001.gz"
        with_gz_ext.write_bytes(gz_bytes)
        without_gz_ext = self.tmp_path / "shard.tfrecord-00000-of-00001"
        without_gz_ext.write_bytes(gz_bytes)

        self.assertEqual(
            [
                bytes(p)
                for p in historical_readers.iter_tfrecord_payloads(with_gz_ext)
            ],
            [b"one", b"two"],
        )
        self.assertEqual(
            [
                bytes(p) for p in historical_readers.iter_tfrecord_payloads(
                    without_gz_ext)
            ],
            [b"one", b"two"],
        )

    def test_empty_and_truncated_tfrecords(self):
        empty_path = self.tmp_path / "empty.tfrecord"
        empty_path.write_bytes(b"")
        self.assertEqual(
            list(historical_readers.iter_tfrecord_payloads(empty_path)),
            [],
        )

        short_header = self.tmp_path / "short_header.tfrecord"
        short_header.write_bytes(b"\x01\x02\x03\x04\x05")
        with self.assertRaisesRegex(RuntimeError, "Truncated TFRecord header"):
            list(historical_readers.iter_tfrecord_payloads(short_header))

        short_payload = self.tmp_path / "short_payload.tfrecord"
        short_payload.write_bytes(struct.pack("<QI", 10, 0) + b"12345")
        with self.assertRaisesRegex(RuntimeError, "Truncated TFRecord payload"):
            list(historical_readers.iter_tfrecord_payloads(short_payload))

        missing_footer_crc = self.tmp_path / "missing_crc.tfrecord"
        missing_footer_crc.write_bytes(struct.pack("<QI", 4, 0) + b"abcd\x00")
        with self.assertRaisesRegex(RuntimeError, "Truncated TFRecord payload"):
            list(historical_readers.iter_tfrecord_payloads(missing_footer_crc))


class IterSvobsFromTfrecordTest(unittest.TestCase):
    """Tests synthetic MCFOptimizedGraph protobuf decoding and error paths."""

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_path = Path(self._tmpdir.name)

    def test_decodes_wire_types_precedence_extra_pvs_and_skips_non_svobs(self):
        # Include wire types 0, 1, 2, 5 and multi-byte varint field numbers
        # (> 15) as non-SVObs noise to confirm clean skipping.
        key_msg = (
            _encode_len_field(1, b"geoId/01001") +
            _encode_len_field(2, b"Count_MedicareEnrollee") +
            _encode_varint_field(3, 300) +  # ignored wire type 0 inside Key
            _encode_len_field(4, b"P1Y"))

        # Both numeric and text set -> _number_value takes precedence over text.
        obs_both = (_encode_len_field(1, b"2016") +
                    _encode_fixed64_field(2, 4675.5) +
                    _encode_len_field(3, b"ignored-text") + _encode_len_field(
                        4,
                        _encode_prop_vals(
                            typed_pvs={"adjustmentType": "priceAgeSexRace"},
                            deprecated_pvs={"measurementMethod": "Dartmouth"},
                        ),
                    ))
        # Text-only observation with >127 byte extra property (multi-byte len)
        # and an ignored empty-key PropVals entry.
        long_note = "x" * 140
        empty_key_entry = _encode_len_field(1, _encode_len_field(1, b""))
        obs_text = (_encode_len_field(1, b"2015") +
                    _encode_len_field(3, b"10,450.25") + _encode_len_field(
                        4,
                        _encode_prop_vals(typed_pvs={"note": long_note}) +
                        empty_key_entry,
                    ))
        # Neither numeric nor text value present.
        obs_empty_val = _encode_len_field(1, b"2014")

        series = (
            _encode_varint_field(9, 16384) +  # ignored non-len field
            _encode_fixed32_field(10, 42) +  # ignored wire type 5
            _encode_len_field(1, key_msg) + _encode_len_field(2, obs_both) +
            _encode_len_field(2, obs_text) +
            _encode_len_field(2, obs_empty_val))

        # MCFOptimizedGraph with non-SVObs fields (field 1 wrong wire type,
        # wire types 0, 1, 5, and field 2 length-delimited) alongside
        # sv_obs_series (field 1, wtype 2).
        opt_graph = (_encode_varint_field(1, 7) +
                     _encode_varint_field(20, 999) +
                     _encode_fixed64_field(21, 3.14) +
                     _encode_fixed32_field(22, 0xABCDEF01) +
                     _encode_len_field(2, b"non-svobs-schema-node") +
                     _encode_len_field(1, series))

        tf_path = self.tmp_path / "graph.tfrecord"
        tf_path.write_bytes(_build_tfrecord_bytes([opt_graph]))

        nodes = list(historical_readers.iter_svobs_from_tfrecord(tf_path))

        self.assertEqual(len(nodes), 3)
        self.assertEqual(
            nodes[0],
            {
                "typeOf": "StatVarObservation",
                "observationAbout": "geoId/01001",
                "variableMeasured": "Count_MedicareEnrollee",
                "observationDate": "2016",
                "observationPeriod": "P1Y",
                "adjustmentType": "priceAgeSexRace",
                "measurementMethod": "Dartmouth",
                "_number_value": 4675.5,
            },
        )
        self.assertNotIn("value", nodes[0])

        self.assertEqual(nodes[1]["observationDate"], "2015")
        self.assertEqual(nodes[1]["value"], "10,450.25")
        self.assertEqual(nodes[1]["note"], long_note)
        self.assertNotIn("", nodes[1])
        self.assertNotIn("_number_value", nodes[1])

        self.assertEqual(nodes[2]["observationDate"], "2014")
        self.assertNotIn("_number_value", nodes[2])
        self.assertNotIn("value", nodes[2])

    def test_proto_decoder_rejects_malformed_and_truncated_wire_inputs(self):
        cases = [
            # Unsupported wire type 3 (start group).
            (b"\x0b", "Unsupported protobuf wire type"),
            # Truncated fixed64 (wire type 1, field 1).
            (b"\x09\x01\x02\x03", "Truncated fixed64"),
            # Truncated length-delimited (wire type 2, field 1, len 5).
            (b"\x0a\x05abc", "Truncated length-delimited"),
            # Truncated fixed32 (wire type 5, field 1).
            (b"\x0d\x01\x02", "Truncated fixed32"),
            # Truncated varint (continuation bit set at EOF).
            (b"\x08\x80", "Truncated protobuf varint"),
            # Overlong varint (> 10 continuation bytes).
            (b"\x08" + (b"\x80" * 11) + b"\x01", "Malformed protobuf varint"),
        ]
        for payload, pattern in cases:
            with self.subTest(pattern=pattern):
                path = self.tmp_path / "bad.tfrecord"
                path.write_bytes(_build_tfrecord_bytes([payload]))
                with self.assertRaisesRegex(ValueError, pattern):
                    list(historical_readers.iter_svobs_from_tfrecord(path))


class IterSvobsFromMcfAndDispatchTest(unittest.TestCase):
    """Tests text MCF parsing boundaries and extension-based file dispatch."""

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_path = Path(self._tmpdir.name)

    def test_iter_svobs_from_mcf_handles_comments_boundaries_colons_and_eof(
            self):
        mcf_path = self.tmp_path / "nodes.mcf"
        mcf_path.write_text(
            "# Leading comment\n"
            "\n"
            "Node: dcid:Count_MedicareEnrollee\n"
            "typeOf: dcs:StatisticalVariable\n"
            "populationType: dcs:MedicareEnrollee\n"
            "\n"
            "Node: E:Obs1\n"
            "typeOf: dcs:StatVarObservation\n"
            "malformed line without colon is ignored\n"
            "observationAbout: dcid:geoId/01001\n"
            "provenance: https://example.org:8443/path:v1\n"
            "value: 4100\n"
            "# Mid-file comment flushes Obs1\n"
            "Node: E:Obs2\n"
            "typeOf: StatVarObservation\n"
            "observationDate: 2015\n"
            "value: 520\n"
            "Node: E:NonObs\n"
            "typeOf: dcs:Place\n"
            "Node: E:Obs3AtEof\n"
            "typeOf: dcs:StatVarObservation\n"
            "observationDate: 2016\n"
            "value: 999",
            encoding="utf-8",
        )

        nodes = list(historical_readers.iter_svobs_from_mcf(mcf_path))

        self.assertEqual(
            [n["Node"] for n in nodes],
            ["E:Obs1", "E:Obs2", "E:Obs3AtEof"],
        )
        self.assertEqual(nodes[0]["observationAbout"], "dcid:geoId/01001")
        self.assertEqual(nodes[0]["provenance"],
                         "https://example.org:8443/path:v1")
        self.assertEqual(nodes[0]["value"], "4100")
        self.assertEqual(nodes[1]["observationDate"], "2015")
        self.assertEqual(nodes[2]["observationDate"], "2016")
        self.assertEqual(nodes[2]["value"], "999")

    def test_iter_svobs_from_mcf_skips_non_svobs_at_eof(self):
        mcf_path = self.tmp_path / "schema_only.mcf"
        mcf_path.write_text(
            "Node: dcid:Count_MedicareEnrollee\n"
            "typeOf: dcs:StatisticalVariable",
            encoding="utf-8",
        )
        self.assertEqual(list(historical_readers.iter_svobs_from_mcf(mcf_path)),
                         [])

    def test_iter_svobs_from_file_dispatches_tfrecord_and_mcf(self):
        mcf_path = self.tmp_path / "nodes.mcf-00000-of-00001"
        mcf_path.write_text(
            "Node: E:McfObs\n"
            "typeOf: dcs:StatVarObservation\n"
            "observationAbout: dcid:geoId/06\n"
            "value: 123\n",
            encoding="utf-8",
        )

        key_msg = (_encode_len_field(1, b"geoId/01001") +
                   _encode_len_field(2, b"Count_MedicareEnrollee") +
                   _encode_len_field(4, b"P1Y"))
        obs_msg = (_encode_len_field(1, b"2016") +
                   _encode_fixed64_field(2, 4100.0))
        opt_graph = _encode_len_field(
            1,
            _encode_len_field(1, key_msg) + _encode_len_field(2, obs_msg),
        )
        tf_path = self.tmp_path / "graph.tfrecord-00000-of-00001.gz"
        tf_path.write_bytes(gzip.compress(_build_tfrecord_bytes([opt_graph])))

        mcf_nodes = list(historical_readers.iter_svobs_from_file(mcf_path))
        tf_nodes = list(historical_readers.iter_svobs_from_file(tf_path))

        self.assertEqual(len(mcf_nodes), 1)
        self.assertEqual(mcf_nodes[0]["value"], "123")
        self.assertEqual(len(tf_nodes), 1)
        self.assertEqual(tf_nodes[0]["_number_value"], 4100.0)
        self.assertEqual(tf_nodes[0]["observationAbout"], "geoId/01001")


if __name__ == "__main__":
    unittest.main()
