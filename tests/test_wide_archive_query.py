"""A missing study-query batch file must not export one capped archive page as the cohort.

The shipped study query names a batch file and a study-date range. When that
file is absent, the query has to stop before any retrieve, or the date range
has to be split into the same five-day requests used when no batch file is
configured. A successful C-FIND that returns only part of the matches is the
whole spreadsheet, and image retrieval is built from that spreadsheet.

These tests fail while a missing batch file still sends the original range as
one request and records the archive's successful partial reply as the cohort.
"""

import csv
import os
import tempfile
import threading
import unittest
from pathlib import Path

import yaml
from pydicom import uid
from pydicom.dataset import Dataset
from pynetdicom import AE, evt
from pynetdicom.sop_class import (
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelMove,
    Verification,
)

# pydicom 3.0.2 removed this name. scp.py still imports it while common.py loads.
if not hasattr(uid, "PILSupportedCompressedPixelTransferSyntaxes"):
    uid.PILSupportedCompressedPixelTransferSyntaxes = []

from common import merge_configs, pydicombatch
from scu import process_request_batch

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "config" / "dicom-template.yml"
PAGE_LIMIT = 1

# One matching study per five-day window, plus studies the query must exclude.
MATCHING = (
    {
        "PatientID": "SYNTH-A",
        "PatientName": "SYNTHETIC^A",
        "AccessionNumber": "ACC-A",
        "StudyInstanceUID": "1.2.3.99999.1",
        "StudyDate": "20240101",
        "StudyDescription": "Synthetic A",
        "ModalitiesInStudy": "XA",
        "QueryRetrieveLevel": "STUDY",
    },
    {
        "PatientID": "SYNTH-B",
        "PatientName": "SYNTHETIC^B",
        "AccessionNumber": "ACC-B",
        "StudyInstanceUID": "1.2.3.99999.2",
        "StudyDate": "20240301",
        "StudyDescription": "Synthetic B",
        "ModalitiesInStudy": "XA",
        "QueryRetrieveLevel": "STUDY",
    },
    {
        "PatientID": "SYNTH-C",
        "PatientName": "SYNTHETIC^C",
        "AccessionNumber": "ACC-C",
        "StudyInstanceUID": "1.2.3.99999.3",
        "StudyDate": "20240601",
        "StudyDescription": "Synthetic C",
        "ModalitiesInStudy": "XA",
        "QueryRetrieveLevel": "STUDY",
    },
)
EXCLUDED = (
    {
        "PatientID": "SYNTH-CT",
        "PatientName": "SYNTHETIC^CT",
        "AccessionNumber": "ACC-CT",
        "StudyInstanceUID": "1.2.3.99999.4",
        "StudyDate": "20240102",
        "StudyDescription": "Synthetic CT",
        "ModalitiesInStudy": "CT",
        "QueryRetrieveLevel": "STUDY",
    },
    {
        "PatientID": "SYNTH-OUT",
        "PatientName": "SYNTHETIC^OUT",
        "AccessionNumber": "ACC-OUT",
        "StudyInstanceUID": "1.2.3.99999.5",
        "StudyDate": "20241201",
        "StudyDescription": "Synthetic outside",
        "ModalitiesInStudy": "XA",
        "QueryRetrieveLevel": "STUDY",
    },
)
STUDIES = MATCHING + EXCLUDED
MATCHING_UIDS = {study["StudyInstanceUID"] for study in MATCHING}


def _dataset(study):
    identifier = Dataset()
    for key, value in study.items():
        setattr(identifier, key, value)
    return identifier


def _matches(identifier, study):
    for element in identifier:
        if element.keyword is None or element.keyword not in study:
            continue
        raw = "" if element.value is None else str(element.value)
        if raw in ("", "*"):
            continue
        if element.keyword == "StudyDate" and "-" in raw:
            start, end = raw.split("-", 1)
            if not (start <= study["StudyDate"] <= end):
                return False
        elif raw != study[element.keyword]:
            return False
    return True


class _Archive:
    """Local query archive. Each C-FIND returns at most PAGE_LIMIT matches, then stops.

    pynetdicom's find SCP sends Success after the handler returns
    (service_class.py, QueryRetrieveServiceClass SCP, final status 0x0000).
    The client stops on that status (association.py, _wrap_find_responses).
    """

    def __init__(self):
        self.echoes = 0
        self.finds = []
        self.moves = []
        self._lock = threading.Lock()
        self.ae = AE(ae_title="PACS_AET")
        self.ae.add_supported_context(Verification)
        self.ae.add_supported_context(StudyRootQueryRetrieveInformationModelFind)
        self.ae.add_supported_context(StudyRootQueryRetrieveInformationModelMove)
        self.server = self.ae.start_server(
            ("127.0.0.1", 0),
            block=False,
            evt_handlers=[
                (evt.EVT_C_ECHO, self._echo),
                (evt.EVT_C_FIND, self._find),
                (evt.EVT_C_MOVE, self._move),
            ],
        )

    def port(self):
        return self.server.server_address[1]

    def close(self):
        self.server.shutdown()

    def _echo(self, event):
        with self._lock:
            self.echoes += 1
        return 0x0000

    def _find(self, event):
        identifier = event.identifier
        recorded = []
        for element in identifier:
            if element.keyword:
                recorded.append(
                    (
                        element.keyword,
                        "" if element.value is None else str(element.value),
                    )
                )
        with self._lock:
            self.finds.append(tuple(recorded))
        matched = [study for study in STUDIES if _matches(identifier, study)]
        for study in matched[:PAGE_LIMIT]:
            yield 0xFF00, _dataset(study)

    def _move(self, event):
        with self._lock:
            self.moves.append(str(event.identifier.StudyInstanceUID))
        yield (None, None)


def _load_template():
    with TEMPLATE.open() as handle:
        return yaml.load(handle, Loader=yaml.FullLoader)


def _write_config(directory, config):
    path = Path(directory) / "dicom.yml"
    with path.open("w") as handle:
        yaml.safe_dump(config, handle)
    return path


def _point_at_archive(config, archive, output):
    config["common"]["pacs"]["hostname"] = "127.0.0.1"
    config["common"]["pacs"]["port"] = archive.port()
    config["c-find"]["threads"] = 1
    config["c-move"]["threads"] = 1
    config["c-find"]["output"]["directory"] = str(output)
    config["c-find"]["output"]["database_file"] = "studies.csv"
    return output / "studies.csv"


def _study_uids(path):
    if not path.is_file():
        return []
    with path.open(newline="") as handle:
        return [row["StudyInstanceUID"] for row in csv.DictReader(handle)]


def _date_values(finds):
    dates = []
    for identifier in finds:
        for key, value in identifier:
            if key == "StudyDate":
                dates.append(value)
    return dates


class TestMissingBatchFileQuery(unittest.TestCase):
    def test_shipped_batch_file_is_absent(self):
        config = _load_template()
        batch = config["c-find"]["elements_batch_file"]
        self.assertTrue(str(batch).startswith("/volume/"))
        self.assertFalse(os.path.exists(batch))
        self.assertEqual(
            config["c-find"]["output"]["database_file"],
            config["c-move"]["elements_batch_file"],
        )

    def test_missing_batch_file_does_not_export_one_capped_page(self):
        archive = _Archive()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = _load_template()
                batch = config["c-find"]["elements_batch_file"]
                self.assertFalse(
                    os.path.exists(batch),
                    "batch file appeared between the existence check and the query",
                )
                spreadsheet = _point_at_archive(config, archive, root / "find")
                _write_config(root, config)
                try:
                    pydicombatch(str(root / "dicom.yml"), "c-find")
                except SystemExit:
                    pass

                exported = _study_uids(spreadsheet)
                moves = []
                if exported:
                    move_output = root / "move"
                    move_output.mkdir()
                    config["c-move"]["elements_batch_file"] = str(spreadsheet)
                    config["c-move"]["output"]["directory"] = str(move_output)
                    config["c-move"]["output"]["database_file"] = "moves.csv"
                    merged = merge_configs(config, "c-move")
                    process_request_batch(merged)
                    moves = list(archive.moves)

                self.assertGreater(
                    archive.echoes, 0, "study query never reached the archive"
                )
                if not archive.finds:
                    self.assertEqual(exported, [])
                    self.assertEqual(moves, [])
                    self.assertFalse((root / "find" / "requests.completed").exists())
                else:
                    detail = f"finds={archive.finds} exported={exported} moves={moves}"
                    self.assertEqual(set(exported), MATCHING_UIDS, detail)
                    self.assertEqual(set(moves), MATCHING_UIDS, detail)
        finally:
            archive.close()

    def test_without_batch_file_key_split_queries_cover_the_cohort(self):
        archive = _Archive()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = _load_template()
                del config["c-find"]["elements_batch_file"]
                spreadsheet = _point_at_archive(config, archive, root / "find")
                _write_config(root, config)
                pydicombatch(str(root / "dicom.yml"), "c-find")
                self.assertGreater(len(archive.finds), 1)
                self.assertEqual(set(_study_uids(spreadsheet)), MATCHING_UIDS)
                self.assertEqual(
                    set(_date_values(archive.finds)) & {"20240101-20240831"}, set()
                )
        finally:
            archive.close()

    def test_move_with_missing_batch_file_sends_no_retrieve(self):
        archive = _Archive()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = _load_template()
                batch = config["c-move"]["elements_batch_file"]
                self.assertFalse(os.path.exists(batch))
                _point_at_archive(config, archive, root / "find")
                config["c-move"]["output"]["directory"] = str(root / "move")
                _write_config(root, config)
                pydicombatch(str(root / "dicom.yml"), "c-move")
                self.assertEqual(archive.moves, [])
                self.assertFalse((root / "move" / "requests.whole").exists())
        finally:
            archive.close()


if __name__ == "__main__":
    unittest.main()
