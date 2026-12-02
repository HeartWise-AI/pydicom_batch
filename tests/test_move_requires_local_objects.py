"""A C-MOVE is complete only when the local receiver commits an object for that move.

The archive's NumberOfCompletedSuboperations is not evidence that an image was
stored. These tests fail while send_move still trusts that count.
"""

import ast
import csv
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path

import pydicom.uid as uid

# pydicom 3.0.2 removed this name. scp.py still imports it at module load.
if not hasattr(uid, "PILSupportedCompressedPixelTransferSyntaxes"):
    uid.PILSupportedCompressedPixelTransferSyntaxes = []

from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ImplicitVRLittleEndian
from pynetdicom import AE, QueryRetrievePresentationContexts, evt
from pynetdicom import association as association_module
from pynetdicom.dimse_primitives import C_MOVE
from pynetdicom.dsutils import decode
from pynetdicom.service_class import QueryRetrieveServiceClass
from pynetdicom.sop_class import (
    CTImageStorage,
    StudyRootQueryRetrieveInformationModelMove,
    Verification,
)

import retry_failed
from scp import SCP
from scu import SCU, batch_stats, failed_requests, process_request_batch, request_from_csv

FORGED_UID = "1.2.826.0.1.3680043.8.498.1001"
PENDING_UID = "1.2.826.0.1.3680043.8.498.1002"
FAILURE_UID = "1.2.826.0.1.3680043.8.498.1003"
STORED_UID = "1.2.826.0.1.3680043.8.498.1004"
STORED_SOP = "1.2.826.0.1.3680043.8.498.9003"


class ArchiveMoveService(QueryRetrieveServiceClass):
    """Peer that can report a completed-suboperation count without storing."""

    store_destination = ("127.0.0.1", 0)
    pending_uids = set()
    failure_uids = set()

    def _move_scp(self, req, context):
        study_uid = _study_uid(req, context)
        if study_uid == STORED_UID:
            return QueryRetrieveServiceClass._move_scp(self, req, context)

        cx_id = context.context_id
        if study_uid in self.pending_uids:
            _send_move_rsp(self, req, cx_id, 0xFF00, 2)
            _send_move_rsp(self, req, cx_id, 0x0000, None)
            return
        if study_uid in self.failure_uids:
            _send_move_rsp(self, req, cx_id, 0xA801, 0)
            return
        _send_move_rsp(self, req, cx_id, 0x0000, 1)


def _study_uid(req, context):
    transfer_syntax = context.transfer_syntax[0]
    req.Identifier.seek(0)
    identifier = decode(
        req.Identifier,
        transfer_syntax.is_implicit_VR,
        transfer_syntax.is_little_endian,
        transfer_syntax.is_deflated,
    )
    return str(identifier.StudyInstanceUID)


def _send_move_rsp(service, req, context_id, status, completed):
    rsp = C_MOVE()
    rsp.MessageIDBeingRespondedTo = req.MessageID
    rsp.AffectedSOPClassUID = req.AffectedSOPClassUID
    rsp.Status = status
    if completed is not None:
        rsp.NumberOfRemainingSuboperations = 0
        rsp.NumberOfCompletedSuboperations = completed
        rsp.NumberOfFailedSuboperations = 0
        rsp.NumberOfWarningSuboperations = 0
    service.dimse.send_msg(rsp, context_id)


def _route_service_class(uid_value):
    if uid_value == StudyRootQueryRetrieveInformationModelMove:
        return ArchiveMoveService
    return _ORIGINAL_SERVICE_CLASS(uid_value)


_ORIGINAL_SERVICE_CLASS = association_module.uid_to_service_class


def _handle_store_move(event):
    dataset = Dataset()
    dataset.file_meta = FileMetaDataset()
    dataset.file_meta.TransferSyntaxUID = ImplicitVRLittleEndian
    dataset.SOPClassUID = CTImageStorage
    dataset.SOPInstanceUID = STORED_SOP
    dataset.PatientID = "PSTORED"
    dataset.StudyInstanceUID = STORED_UID
    dataset.SeriesInstanceUID = "1.2.826.0.1.3680043.8.498.9002"
    dataset.Modality = "CT"
    yield ArchiveMoveService.store_destination
    yield 1
    yield 0xFF00, dataset


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_until_listening(port):
    deadline = time.time() + 5
    while time.time() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.2)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    raise RuntimeError("listener did not start on port {0}".format(port))


def _study_uids(path):
    if not os.path.exists(path):
        return set()
    found = set()
    for row in request_from_csv(path):
        for item in ast.literal_eval(row["elements"]):
            if item.startswith("StudyInstanceUID="):
                found.add(item.split("=", 1)[1])
    return found


def _dcm_files(directory):
    return sorted(str(path) for path in Path(directory).rglob("*.dcm"))


class MoveRequiresLocalObjects(unittest.TestCase):
    def setUp(self):
        self._service_class = association_module.uid_to_service_class
        association_module.uid_to_service_class = _route_service_class
        self._create_ae = SCU.create_ae

        def create_ae(scu):
            ae = self._create_ae(scu)
            ae.acse_timeout = 5
            ae.dimse_timeout = 5
            ae.network_timeout = 5
            return ae

        SCU.create_ae = create_ae
        ArchiveMoveService.pending_uids = set()
        ArchiveMoveService.failure_uids = set()
        self.output = tempfile.mkdtemp()
        self.archive_port = _free_port()
        self.store_port = _free_port()
        ArchiveMoveService.store_destination = ("127.0.0.1", self.store_port)
        self.prior = os.path.join(self.output, "prior-study.dcm")
        with open(self.prior, "wb") as handle:
            handle.write(b"prior")
        self.archive = self._start_archive()
        self.scp = SCP(self._config([]))
        self.scp.start_server()
        _wait_until_listening(self.archive_port)
        _wait_until_listening(self.store_port)

    def tearDown(self):
        association_module.uid_to_service_class = self._service_class
        SCU.create_ae = self._create_ae
        try:
            self.scp.stop_server()
        except Exception:
            pass
        try:
            self.archive.shutdown()
        except Exception:
            pass

    def _config(self, rows):
        csv_path = os.path.join(self.output, "studies.csv")
        with open(csv_path, "w", newline="") as handle:
            writer = csv.DictWriter(
                handle, fieldnames=["PatientID", "StudyInstanceUID", "QueryRetrieveLevel"]
            )
            writer.writeheader()
            writer.writerows(rows)
        return {
            "pacs": {"hostname": "127.0.0.1", "port": self.archive_port, "aet": "ARCHIVE"},
            "local": {"port": self.store_port, "aet": "LOCAL"},
            "schedule": {"enabled": False},
            "anonymization": {"enabled": False},
            "request": {
                "type": "c-move",
                "threads": 1,
                "throttle_time": 0,
                "model": "study",
                "elements_batch_file": csv_path,
                "elements": [
                    "PatientID=*",
                    "StudyInstanceUID=*",
                    "QueryRetrieveLevel=STUDY",
                ],
            },
            "output": {
                "directory": self.output,
                "database_file": "database.csv",
                "directory_structure": "PatientID/StudyInstanceUID/SeriesInstanceUID",
                "filename": "SOPInstanceUID",
                "decompress": False,
            },
        }

    def _start_archive(self):
        ae = AE(ae_title="ARCHIVE")
        ae.supported_contexts = list(QueryRetrievePresentationContexts)
        ae.add_supported_context(Verification)
        ae.add_requested_context(CTImageStorage, ImplicitVRLittleEndian)
        ae.acse_timeout = 5
        ae.dimse_timeout = 5
        ae.network_timeout = 5
        server = ae.start_server(
            ("127.0.0.1", self.archive_port),
            block=False,
            evt_handlers=[(evt.EVT_C_MOVE, _handle_store_move)],
        )
        return server

    def _retrieve(self, rows):
        before = _dcm_files(self.output)
        process_request_batch(self._config(rows))
        failed = os.path.join(self.output, "requests.failed")
        completed = os.path.join(self.output, "requests.completed")
        return {
            "before": before,
            "after": _dcm_files(self.output),
            "failed": _study_uids(failed),
            "completed": _study_uids(completed),
            "failed_path": failed,
            "successful": batch_stats.successful_requests,
            "failures": batch_stats.failed_requests,
            "file_count": self.scp.file_count,
        }

    def test_success_count_without_stored_object_is_failed(self):
        result = self._retrieve(
            [{"PatientID": "PFORGED", "StudyInstanceUID": FORGED_UID, "QueryRetrieveLevel": "STUDY"}]
        )

        self.assertNotIn(FORGED_UID, result["completed"])
        self.assertIn(FORGED_UID, result["failed"])
        self.assertEqual(result["successful"], 0)
        self.assertEqual(result["failures"], 1)
        self.assertEqual(result["after"], result["before"])
        self.assertEqual(result["file_count"], 0)
        self.assertTrue(os.path.exists(self.prior))

    def test_pending_count_without_stored_object_is_failed(self):
        ArchiveMoveService.pending_uids = {PENDING_UID}
        result = self._retrieve(
            [{"PatientID": "PPENDING", "StudyInstanceUID": PENDING_UID, "QueryRetrieveLevel": "STUDY"}]
        )

        self.assertNotIn(PENDING_UID, result["completed"])
        self.assertIn(PENDING_UID, result["failed"])
        self.assertEqual(result["successful"], 0)
        self.assertEqual(result["failures"], 1)
        self.assertEqual(result["file_count"], 0)

    def test_retry_list_includes_unstored_study_while_another_study_failed(self):
        ArchiveMoveService.failure_uids = {FAILURE_UID}
        result = self._retrieve(
            [
                {"PatientID": "PFORGED", "StudyInstanceUID": FORGED_UID, "QueryRetrieveLevel": "STUDY"},
                {"PatientID": "PFAIL", "StudyInstanceUID": FAILURE_UID, "QueryRetrieveLevel": "STUDY"},
            ]
        )

        self.assertNotIn(FORGED_UID, result["completed"])
        self.assertEqual(result["failed"], {FORGED_UID, FAILURE_UID})
        self.assertEqual(result["successful"], 0)
        self.assertEqual(result["failures"], 2)

        retry_csv = os.path.join(self.output, "failed_retry.csv")
        old_argv = sys.argv
        sys.argv = ["retry_failed.py", result["failed_path"], "-o", retry_csv]
        try:
            retry_failed.main()
        finally:
            sys.argv = old_argv
        with open(retry_csv, newline="") as handle:
            retried = {row["StudyInstanceUID"] for row in csv.DictReader(handle)}
        self.assertEqual(retried, {FORGED_UID, FAILURE_UID})

        config = self._config([])
        retried_requests = failed_requests(config)
        retried_uids = set()
        for request in retried_requests:
            for item in request["elements"]:
                if item.startswith("StudyInstanceUID="):
                    retried_uids.add(item.split("=", 1)[1])
        self.assertEqual(retried_uids, {FORGED_UID, FAILURE_UID})

    def test_stored_object_is_completed(self):
        result = self._retrieve(
            [{"PatientID": "PSTORED", "StudyInstanceUID": STORED_UID, "QueryRetrieveLevel": "STUDY"}]
        )

        self.assertIn(STORED_UID, result["completed"])
        self.assertNotIn(STORED_UID, result["failed"])
        self.assertEqual(result["successful"], 1)
        self.assertEqual(result["failures"], 0)
        self.assertGreater(result["file_count"], 0)
        self.assertTrue(any(path != self.prior for path in result["after"]))


if __name__ == "__main__":
    unittest.main()
