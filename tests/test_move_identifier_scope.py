"""A study move must not turn a blank or wildcard identifier into a retrieval.

The date-bounded study query writes Patient ID and Study Instance UID into
the spreadsheet. Image retrieval copies those cells into the C-MOVE
identifier. With the query/retrieve service in pynetdicom 2.0.2, a
zero-length Study Instance UID matches every study for the remaining keys,
and the local storage receiver writes those instances into the export
directory.

These tests fail while that identifier is sent. They pass when the row is
recorded under requests.failed and no instance outside the named study is
stored.
"""

import logging
import os
import re
import shutil
import tempfile
import threading
import unittest

import pydicom.config
import pydicom.uid
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian
from pynetdicom import AE, evt
from pynetdicom.apps.qrscp.db import add_instance, create
from pynetdicom.apps.qrscp.handlers import handle_move
from pynetdicom.sop_class import (
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelMove,
    Verification,
)
from sqlalchemy.orm import sessionmaker

if not hasattr(pydicom.uid, "PILSupportedCompressedPixelTransferSyntaxes"):
    pydicom.uid.PILSupportedCompressedPixelTransferSyntaxes = []

import scp
import scu

IN_UID = "1.2.840.99999.1"
OUT_UID = "1.2.840.99999.2"
OTHER_UID = "1.2.840.99999.3"
IN_SOP = "1.2.840.99999.1.1"
OUT_SOP = "1.2.840.99999.2.1"
OTHER_SOP = "1.2.840.99999.3.1"
PATIENT_A = "PAT-A"
PATIENT_B = "PAT-B"
SINGLE_UID = re.compile(r"^[0-9]+(?:\.[0-9]+)+$")
UNIVERSAL_STUDY = re.compile(r"StudyInstanceUID=(?![0-9])")

FIND_ELEMENTS = [
    "PatientID=*",
    "StudyDate=20240101-20240831",
    "PatientName=*",
    "AccessionNumber=*",
    "StudyInstanceUID=*",
    "StudyDescription=*",
    "ModalitiesInStudy=CT",
    "QueryRetrieveLevel=STUDY",
]


def _instance(patient_id, study_uid, study_date, sop_uid, series_suffix="1"):
    dataset = Dataset()
    dataset.PatientID = patient_id
    dataset.PatientName = "Synthetic"
    dataset.StudyInstanceUID = study_uid
    dataset.StudyDate = study_date
    dataset.StudyTime = "120000"
    dataset.AccessionNumber = "A" + sop_uid[-3:].replace(".", "")
    dataset.StudyID = "1"
    dataset.SeriesInstanceUID = study_uid + "." + series_suffix
    dataset.Modality = "CT"
    dataset.SeriesNumber = 1
    dataset.SOPInstanceUID = sop_uid
    dataset.InstanceNumber = 1
    dataset.SOPClassUID = CTImageStorage
    dataset.file_meta = FileMetaDataset()
    dataset.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    dataset.file_meta.MediaStorageSOPClassUID = CTImageStorage
    dataset.file_meta.MediaStorageSOPInstanceUID = sop_uid
    return dataset


def _response(patient_id, study_uid):
    dataset = Dataset()
    dataset.PatientID = patient_id
    dataset.PatientName = "Synthetic"
    dataset.StudyDate = "20240115"
    dataset.AccessionNumber = "A100"
    dataset.StudyInstanceUID = study_uid
    dataset.StudyDescription = "Synthetic"
    dataset.ModalitiesInStudy = "CT"
    dataset.QueryRetrieveLevel = "STUDY"
    return dataset


def _text(path):
    with open(path) as handle:
        return handle.read()


def _stored_sops(directory):
    found = []
    for root, _dirs, files in os.walk(directory):
        for name in files:
            if name.endswith(".dcm"):
                found.append(name[:-4])
    return sorted(found)


class MoveIdentifierScopeTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        pydicom.config.use_none_as_empty_text_VR_value = False
        scu.continue_extraction = True
        self.received = []
        self.tmp = tempfile.mkdtemp()
        self.find_dir = os.path.join(self.tmp, "find")
        self.move_dir = os.path.join(self.tmp, "move")
        self.archive_dir = os.path.join(self.tmp, "archive")
        os.makedirs(self.find_dir)
        os.makedirs(self.move_dir)
        os.makedirs(self.archive_dir)
        self.db_url = "sqlite:///" + os.path.join(self.archive_dir, "qr.db")
        engine = create(self.db_url)
        session = sessionmaker(bind=engine)()
        for dataset in (
            _instance(PATIENT_A, IN_UID, "20240115", IN_SOP),
            _instance(PATIENT_A, OUT_UID, "20200101", OUT_SOP),
            _instance(PATIENT_B, OTHER_UID, "20200102", OTHER_SOP),
        ):
            path = os.path.join(self.archive_dir, dataset.SOPInstanceUID + ".dcm")
            dataset.save_as(path, write_like_original=False)
            add_instance(dataset, session, path)
        session.commit()
        session.close()
        self.storage = None
        self.archive = None

    def tearDown(self):
        if self.archive is not None:
            self.archive.shutdown()
        if self.storage is not None:
            self.storage.stop_server()
        pydicom.config.use_none_as_empty_text_VR_value = False
        logging.disable(logging.NOTSET)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _start_archive(self, responses):
        received = self.received
        db_url = self.db_url
        storage_port = self.storage.scp.server_address[1]
        logger = logging.getLogger("move-identifier-scope")

        def handle_find(event):
            for dataset in responses:
                yield 0xFF00, dataset
            yield 0x0000, None

        def handle_echo(event):
            return 0x0000

        def handle_c_move(event):
            # Same setting qrscp.py applies before it decodes a request.
            pydicom.config.use_none_as_empty_text_VR_value = True
            identifier = event.identifier
            received.append(
                {
                    "PatientID": ""
                    if "PatientID" not in identifier or identifier["PatientID"].is_empty
                    else str(identifier.PatientID),
                    "StudyInstanceUID": ""
                    if "StudyInstanceUID" not in identifier
                    or identifier["StudyInstanceUID"].is_empty
                    else str(identifier.StudyInstanceUID),
                }
            )
            destinations = {event.move_destination: ("127.0.0.1", storage_port)}
            yield from handle_move(event, destinations, db_url, None, logger)

        application = AE(ae_title="ARCHIVE")
        application.add_supported_context(Verification)
        application.add_supported_context(StudyRootQueryRetrieveInformationModelFind)
        application.add_supported_context(StudyRootQueryRetrieveInformationModelMove)
        self.archive = application.start_server(
            ("127.0.0.1", 0),
            block=False,
            evt_handlers=[
                (evt.EVT_C_ECHO, handle_echo),
                (evt.EVT_C_FIND, handle_find),
                (evt.EVT_C_MOVE, handle_c_move),
            ],
        )

    def _move_config(self):
        port = self.archive.server_address[1] if self.archive is not None else 0
        return {
            "pacs": {
                "hostname": "127.0.0.1",
                "port": port,
                "aet": "ARCHIVE",
            },
            "local": {"aet": "BATCH_SCU", "port": 0},
            "schedule": {
                "enabled": False,
                "start_time": "00:00",
                "end_time": "23:59",
                "timezone": "UTC",
            },
            "anonymization": {"enabled": False},
            "request": {
                "type": "c-move",
                "threads": 1,
                "throttle_time": 0,
                "model": "study",
                "elements_batch_file": os.path.join(self.find_dir, "database.csv"),
                "elements": [
                    "PatientID=*",
                    "StudyInstanceUID=*",
                    "QueryRetrieveLevel=STUDY",
                ],
            },
            "output": {
                "directory": self.move_dir,
                "database_file": "database.csv",
                "directory_structure": "PatientID/StudyInstanceUID/SeriesInstanceUID",
                "filename": "SOPInstanceUID",
                "decompress": False,
            },
        }

    def _start_storage(self, config):
        self.storage = scp.SCP(config)
        self.storage.start_server()
        config["local"]["port"] = self.storage.scp.server_address[1]

    def _write_query_spreadsheet(self, responses):
        config = self._move_config()
        config["request"]["type"] = "c-find"
        config["request"].pop("elements_batch_file")
        config["request"]["elements"] = list(FIND_ELEMENTS)
        config["output"] = {"directory": self.find_dir, "database_file": "database.csv"}
        client = scu.SCU(config)
        client.pbar = None
        client.pbar_lock = threading.Lock()
        client.association = client.ae.associate(
            "127.0.0.1", self.archive.server_address[1], ae_title="ARCHIVE"
        )
        self.assertTrue(client.association.is_established)
        try:
            client.send_find(
                {
                    "type": "c-find",
                    "elements": list(FIND_ELEMENTS),
                    "throttle_time": 0,
                    "threads": 1,
                }
            )
        finally:
            if client.association.is_established:
                client.association.release()

    def _run_move(self, responses):
        self._start_storage(self._move_config())
        self._start_archive(responses)
        self._write_query_spreadsheet(responses)
        scu.process_request_batch(self._move_config())
        self.storage.stop_server()
        self.storage = None
        return _stored_sops(self.move_dir)

    def _assert_specific(self, stored, allowed_sops):
        for identifier in self.received:
            self.assertRegex(identifier["StudyInstanceUID"], SINGLE_UID)
            self.assertNotIn("*", identifier["PatientID"])
            self.assertTrue(identifier["PatientID"])
        self.assertTrue(set(stored).issubset(set(allowed_sops)))

    def test_empty_study_uid_does_not_export_other_studies_for_that_patient(self):
        stored = self._run_move([_response(PATIENT_A, "")])
        self._assert_specific(stored, set())
        failed = _text(os.path.join(self.move_dir, "requests.failed"))
        self.assertRegex(failed, UNIVERSAL_STUDY)

    def test_empty_patient_and_study_do_not_export_the_archive(self):
        stored = self._run_move([_response("", "")])
        self._assert_specific(stored, set())
        failed = _text(os.path.join(self.move_dir, "requests.failed"))
        self.assertRegex(failed, UNIVERSAL_STUDY)

    def test_star_patient_id_and_empty_study_uid_do_not_export_the_archive(self):
        stored = self._run_move([_response("*", "")])
        self._assert_specific(stored, set())
        failed = _text(os.path.join(self.move_dir, "requests.failed"))
        self.assertRegex(failed, UNIVERSAL_STUDY)

    def test_valid_row_exports_only_that_study(self):
        stored = self._run_move([_response(PATIENT_A, IN_UID)])
        self._assert_specific(stored, {IN_SOP})
        self.assertEqual([IN_SOP], stored)

    def test_mixed_sheet_exports_the_named_study_only(self):
        stored = self._run_move(
            [_response(PATIENT_A, IN_UID), _response(PATIENT_A, "")]
        )
        self._assert_specific(stored, {IN_SOP})
        self.assertEqual([IN_SOP], stored)
        failed = _text(os.path.join(self.move_dir, "requests.failed"))
        self.assertRegex(failed, UNIVERSAL_STUDY)
        completed = _text(os.path.join(self.move_dir, "requests.completed"))
        self.assertIn(IN_UID, completed)

    def test_retry_does_not_send_a_saved_universal_study_uid(self):
        config = self._move_config()
        self._start_storage(config)
        self._start_archive([_response(PATIENT_A, "")])
        self._write_query_spreadsheet([_response(PATIENT_A, "")])
        scu.create_requests(self._move_config())
        whole = os.path.join(self.move_dir, "requests.whole")
        failed = os.path.join(self.move_dir, "requests.failed")
        shutil.copy(whole, failed)
        with open(
            os.path.join(self.find_dir, "database.csv"), "w", newline=""
        ) as handle:
            handle.write("PatientID,StudyInstanceUID,StudyDate\n")
            handle.write(f"{PATIENT_A},{IN_UID},20240115\n")
        self.received.clear()
        scu.process_request_batch(self._move_config())
        self.storage.stop_server()
        self.storage = None
        stored = _stored_sops(self.move_dir)
        self._assert_specific(stored, {IN_SOP})
        self.assertNotIn(OUT_SOP, stored)
        self.assertNotIn(OTHER_SOP, stored)


if __name__ == "__main__":
    unittest.main()
