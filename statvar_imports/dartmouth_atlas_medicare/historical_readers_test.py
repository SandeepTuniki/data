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
"""Unit tests for Dartmouth Atlas historical_readers streaming parsers."""

import gzip
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

from statvar_imports.dartmouth_atlas_medicare import historical_readers


def _frame_record(payload: bytes, crc: bytes = b"\x00" * 4) -> bytes:
    return struct.pack("<Q", len(payload)) + crc + payload + crc


class IterTfrecordPayloadsTest(unittest.TestCase):
    """Tests TFRecord payload framing, gzip detection, and truncation errors."""

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_path = Path(self._tmpdir.name)

    def test_reads_plain_records_and_ignores_crc_bytes(self):
        path = self.tmp_path / "records.tfrecord"
        path.write_bytes(
            _frame_record(b"hello", crc=b"\x12\x34\x56\x78") +
            _frame_record(b"world", crc=b"\xde\xad\xbe\xef"))

        payloads = list(
            map(bytes, historical_readers.iter_tfrecord_payloads(path)))

        self.assertEqual(payloads, [b"hello", b"world"])

    def test_reads_gzipped_records_by_gz_suffix(self):
        path = self.tmp_path / "records.tfrecord.gz"
        path.write_bytes(
            gzip.compress(_frame_record(b"hello") + _frame_record(b"world")))

        payloads = list(
            map(bytes, historical_readers.iter_tfrecord_payloads(path)))

        self.assertEqual(payloads, [b"hello", b"world"])

    def test_reads_gzipped_records_by_magic_bytes_without_gz_suffix(self):
        path = self.tmp_path / "records.tfrecord-00000-of-00001"
        path.write_bytes(gzip.compress(_frame_record(b"hello")))

        payloads = list(
            map(bytes, historical_readers.iter_tfrecord_payloads(path)))

        self.assertEqual(payloads, [b"hello"])

    def test_yields_nothing_for_empty_file(self):
        path = self.tmp_path / "empty.tfrecord"
        path.write_bytes(b"")

        payloads = list(historical_readers.iter_tfrecord_payloads(path))

        self.assertEqual(payloads, [])

    def test_raises_on_truncated_header(self):
        path = self.tmp_path / "short_header.tfrecord"
        path.write_bytes(b"\x01\x02\x03\x04\x05")

        with self.assertRaisesRegex(RuntimeError, "Truncated TFRecord header"):
            list(historical_readers.iter_tfrecord_payloads(path))

    def test_raises_on_truncated_payload(self):
        path = self.tmp_path / "short_payload.tfrecord"
        path.write_bytes(struct.pack("<Q", 10) + b"\x00" * 4 + b"hello")

        with self.assertRaisesRegex(RuntimeError, "Truncated TFRecord payload"):
            list(historical_readers.iter_tfrecord_payloads(path))

    def test_raises_on_truncated_footer(self):
        path = self.tmp_path / "short_footer.tfrecord"
        path.write_bytes(
            struct.pack("<Q", 5) + b"\x00" * 4 + b"hello" + b"\x00")

        with self.assertRaisesRegex(RuntimeError, "Truncated TFRecord payload"):
            list(historical_readers.iter_tfrecord_payloads(path))


class IterSvobsFromMcfTest(unittest.TestCase):
    """Tests text MCF StatVarObservation streaming and boundary handling."""

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_path = Path(self._tmpdir.name)

    def test_parses_statvar_observation_fields(self):
        path = self.tmp_path / "obs.mcf"
        path.write_text(
            "Node: E:Obs1\ntypeOf: dcs:StatVarObservation\n"
            "observationAbout: dcid:geoId/01001\nvalue: 4100\n",
            encoding="utf-8",
        )

        nodes = list(historical_readers.iter_svobs_from_mcf(path))

        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["Node"], "E:Obs1")
        self.assertEqual(nodes[0]["observationAbout"], "dcid:geoId/01001")
        self.assertEqual(nodes[0]["value"], "4100")

    def test_skips_non_observation_nodes(self):
        path = self.tmp_path / "mixed.mcf"
        path.write_text(
            "Node: dcid:Count_MedicareEnrollee\n"
            "typeOf: dcs:StatisticalVariable\n\n"
            "Node: E:Obs1\ntypeOf: dcs:StatVarObservation\nvalue: 4100\n",
            encoding="utf-8",
        )

        nodes = list(historical_readers.iter_svobs_from_mcf(path))

        self.assertEqual([n["Node"] for n in nodes], ["E:Obs1"])

    def test_flushes_nodes_on_comments_and_blank_lines(self):
        path = self.tmp_path / "comments.mcf"
        path.write_text(
            "# Leading comment\n\n"
            "Node: E:Obs1\ntypeOf: dcs:StatVarObservation\nvalue: 4100\n"
            "# Mid-file comment boundary\n"
            "Node: E:Obs2\ntypeOf: dcs:StatVarObservation\nvalue: 520\n",
            encoding="utf-8",
        )

        nodes = list(historical_readers.iter_svobs_from_mcf(path))

        self.assertEqual([(n["Node"], n["value"]) for n in nodes],
                         [("E:Obs1", "4100"), ("E:Obs2", "520")])

    def test_preserves_colons_in_property_values(self):
        path = self.tmp_path / "colons.mcf"
        path.write_text(
            "Node: E:Obs1\ntypeOf: dcs:StatVarObservation\n"
            "provenance: https://example.org:8443/path:v1\n",
            encoding="utf-8",
        )

        nodes = list(historical_readers.iter_svobs_from_mcf(path))

        self.assertEqual(nodes[0]["provenance"],
                         "https://example.org:8443/path:v1")

    def test_preserves_prefixed_and_unprefixed_type_and_values(self):
        path = self.tmp_path / "prefixes.mcf"
        path.write_text(
            "Node: E:Prefixed\ntypeOf: dcs:StatVarObservation\n"
            "observationAbout: dcid:geoId/01001\n"
            "Node: E:Unprefixed\ntypeOf: StatVarObservation\n"
            "observationAbout: geoId/06001\n",
            encoding="utf-8",
        )

        nodes = list(historical_readers.iter_svobs_from_mcf(path))

        self.assertEqual([(n["typeOf"], n["observationAbout"]) for n in nodes],
                         [("dcs:StatVarObservation", "dcid:geoId/01001"),
                          ("StatVarObservation", "geoId/06001")])

    def test_flushes_observation_at_eof_without_trailing_newline(self):
        path = self.tmp_path / "no_newline.mcf"
        path.write_text(
            "Node: E:ObsAtEof\ntypeOf: dcs:StatVarObservation\nvalue: 999",
            encoding="utf-8",
        )

        nodes = list(historical_readers.iter_svobs_from_mcf(path))

        self.assertEqual([(n["Node"], n["value"]) for n in nodes],
                         [("E:ObsAtEof", "999")])


class IterSvobsFromFileTest(unittest.TestCase):
    """Tests filename-based dispatch between MCF and TFRecord readers."""

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_path = Path(self._tmpdir.name)

    def test_dispatches_mcf_file_to_mcf_reader(self):
        path = self.tmp_path / "nodes.mcf-00000-of-00001"
        path.write_text(
            "Node: E:McfObs\ntypeOf: dcs:StatVarObservation\nvalue: 123\n",
            encoding="utf-8",
        )

        nodes = list(historical_readers.iter_svobs_from_file(path))

        self.assertEqual([(n["Node"], n["value"]) for n in nodes],
                         [("E:McfObs", "123")])

    def test_dispatches_plain_tfrecord_to_tfrecord_reader(self):
        path = self.tmp_path / "graph.tfrecord"
        path.write_bytes(_frame_record(b"payload"))
        expected = {"typeOf": "StatVarObservation", "value": "4100"}

        with mock.patch.object(historical_readers,
                               "iter_svobs_from_tfrecord",
                               return_value=iter([expected])) as mock_reader:
            nodes = list(historical_readers.iter_svobs_from_file(path))

        self.assertEqual(nodes, [expected])
        mock_reader.assert_called_once_with(path)

    def test_dispatches_gzipped_tfrecord_to_tfrecord_reader(self):
        path = self.tmp_path / "graph.tfrecord-00000-of-00001.gz"
        path.write_bytes(gzip.compress(_frame_record(b"payload")))
        expected = {"typeOf": "StatVarObservation", "value": "4100"}

        with mock.patch.object(historical_readers,
                               "iter_svobs_from_tfrecord",
                               return_value=iter([expected])) as mock_reader:
            nodes = list(historical_readers.iter_svobs_from_file(path))

        self.assertEqual(nodes, [expected])
        mock_reader.assert_called_once_with(path)


if __name__ == "__main__":
    unittest.main()
