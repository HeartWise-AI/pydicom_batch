"""A documented retry must not drop studies when the archive resets the association.

failed_requests() reads requests.failed and deletes it before those studies are
sent again. These tests drive that retry through process_request_batch against
a local archive (pynetdicom 2.0.2, the version in requirements.txt). The archive
records one failure, then aborts the association and rejects the retries. Every
study from the failed list must still be in requests.completed or
requests.failed, the batch call must return, and the next run must send every
study that was not completed.
"""

import ast
import logging
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

from pynetdicom import AE, evt
from pynetdicom.sop_class import (
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelMove,
    Verification,
)

import scu

_ORIGINAL_SLEEP = time.sleep


def _sleep_unless_scu(seconds):
    # The retry loop sleeps up to 60s, 30 times. Skip those waits. Association
    # attempts themselves still run. Sleeps outside scu.py stay real so the
    # archive can finish sending a reject or abort.
    caller = sys._getframe(1).f_code.co_filename
    if caller.endswith(os.sep + "scu.py") and "site-packages" not in caller:
        return
    _ORIGINAL_SLEEP(seconds)


class _QuietBar:
    def __init__(self, *args, **kwargs):
        pass

    def update(self, *args, **kwargs):
        pass

    def close(self):
        pass

    def set_description(self, *args, **kwargs):
        pass


_ORIGINAL_CREATE_AE = scu.SCU.create_ae


def _create_ae_bounded(self):
    # Production ACSE timeout is 300s. A rejected association returns
    # immediately; the shorter timeout only bounds a lost reject.
    ae = _ORIGINAL_CREATE_AE(self)
    ae.acse_timeout = 2
    ae.dimse_timeout = 2
    ae.network_timeout = 2
    return ae


def _quiet_logging(output_dir, log_level=logging.INFO):
    logger = logging.getLogger("pydicom_batch")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    logger.setLevel(logging.CRITICAL)
    return logger


def _study_uids(path):
    found = set()
    for row in scu.request_from_csv(path):
        for element in ast.literal_eval(row["elements"]):
            if element.startswith("StudyInstanceUID="):
                found.add(element.split("=", 1)[1])
    return found


class _Archive:
    """Local query/retrieve archive.

    disrupt: accept one association per worker, fail that association's first
    retrieve or query, abort the association on the next one, and reject every
    association after the workers' first connections.
    record: accept queries and retrieves, remember each Study Instance UID, and
    answer with a failure status so no image transfer is required.
    """

    def __init__(self, mode, allowed_associations=1):
        self.mode = mode
        self.allowed_associations = allowed_associations
        self.requested = []
        self.lock = threading.Lock()
        self.qr_assocs = 0
        self.per_assoc = {}
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()
        ae = AE(ae_title="PACS_AET")
        ae.maximum_associations = 64
        for sop in (
            Verification,
            StudyRootQueryRetrieveInformationModelMove,
            StudyRootQueryRetrieveInformationModelFind,
        ):
            ae.add_supported_context(sop)
        self.server = ae.start_server(
            ("127.0.0.1", self.port),
            block=False,
            evt_handlers=[
                (evt.EVT_REQUESTED, self._on_requested),
                (evt.EVT_C_ECHO, lambda event: 0x0000),
                (evt.EVT_C_MOVE, self._on_move),
                (evt.EVT_C_FIND, self._on_find),
            ],
        )

    def stop(self):
        server = self.server
        self.server = None
        if server is not None:
            server.shutdown()

    def _echo_only(self, event):
        contexts = event.assoc.requestor.primitive.presentation_context_definition_list
        return all(str(context.abstract_syntax) == str(Verification) for context in contexts)

    def _on_requested(self, event):
        if self._echo_only(event) or self.mode == "record":
            return
        with self.lock:
            self.qr_assocs += 1
            reject = self.qr_assocs > self.allowed_associations
        if reject:
            # Transient reject, ACSE service-user, no reason given.
            # pynetdicom 2.0.2 acse.py send_reject sets is_rejected.
            # Hold the socket open so the requestor can read the reject
            # before this reactor closes it.
            event.assoc.acse.send_reject(0x02, 0x01, 0x01)
            _ORIGINAL_SLEEP(1.0)

    def _remember(self, event):
        uid = str(event.identifier.StudyInstanceUID)
        with self.lock:
            self.requested.append(uid)
            seen = self.per_assoc.get(id(event.assoc), 0) + 1
            self.per_assoc[id(event.assoc)] = seen
        return seen

    def _on_move(self, event):
        number = self._remember(event)
        if self.mode == "record" or number == 1:
            # (None, None) makes pynetdicom 2.0.2 _move_scp send 0xA801.
            yield (None, None)
            return
        event.assoc.abort()

    def _on_find(self, event):
        number = self._remember(event)
        if self.mode == "record" or number == 1:
            yield (0xA700, None)
            return
        event.assoc.abort()


def _seed(directory, operation, threads, uids):
    csv_path = os.path.join(directory, "studies.csv")
    with open(csv_path, "w", newline="") as handle:
        handle.write("AccessionNumber,PatientID,StudyInstanceUID,StudyDate\n")
        for index, uid in enumerate(uids, start=1):
            handle.write(f"A{index},SYNTH{index},{uid},2024010{index}\n")
    requests = []
    for index, uid in enumerate(uids, start=1):
        requests.append(
            {
                "type": operation,
                "threads": threads,
                "throttle_time": 0,
                "model": "study",
                "elements": sorted(
                    [
                        f"PatientID=SYNTH{index}",
                        f"StudyInstanceUID={uid}",
                        "QueryRetrieveLevel=STUDY",
                        f"StudyDate=2024010{index}",
                    ]
                ),
            }
        )
    whole = os.path.join(directory, "requests.whole")
    failed = os.path.join(directory, "requests.failed")
    for request in requests:
        scu.dict_to_csv(request, whole, request.keys())
        scu.dict_to_csv(request, failed, request.keys())
    return {
        "pacs": {"hostname": "127.0.0.1", "port": 0, "aet": "PACS_AET"},
        "local": {"aet": "MY_AET", "port": 11199},
        "request": {
            "type": operation,
            "threads": threads,
            "throttle_time": 0,
            "model": "study",
            "elements": [
                "PatientID=*",
                "StudyInstanceUID=*",
                "QueryRetrieveLevel=STUDY",
            ],
            "elements_batch_file": csv_path,
        },
        "output": {
            "directory": directory,
            "database_file": os.path.join(directory, "db.csv"),
        },
    }


def _run_batch(config):
    scu.continue_extraction = True
    try:
        scu.process_request_batch(config)
    except SystemExit as exc:
        return exc
    except Exception as exc:
        return exc
    return None


class RetryFailureListLossTest(unittest.TestCase):
    def setUp(self):
        time.sleep = _sleep_unless_scu
        self._logging = scu.setup_logging
        self._bar = scu.tqdm.tqdm
        self._create_ae = scu.SCU.create_ae
        scu.setup_logging = _quiet_logging
        scu.tqdm.tqdm = _QuietBar
        scu.SCU.create_ae = _create_ae_bounded
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.addCleanup(setattr, time, "sleep", _ORIGINAL_SLEEP)
        self.addCleanup(setattr, scu, "setup_logging", self._logging)
        self.addCleanup(setattr, scu.tqdm, "tqdm", self._bar)
        self.addCleanup(setattr, scu.SCU, "create_ae", self._create_ae)

    def _assert_retry_survives(self, operation, threads, count):
        series = "1" if operation == "c-move" else "2"
        uids = [f"1.2.3.{series}.{index}" for index in range(1, count + 1)]
        directory = self._tmpdir.name
        config = _seed(directory, operation, threads, uids)
        disrupt = _Archive("disrupt", allowed_associations=threads)
        self.addCleanup(disrupt.stop)
        config["pacs"]["port"] = disrupt.port

        error = _run_batch(config)
        completed = _study_uids(os.path.join(directory, "requests.completed"))
        failed = _study_uids(os.path.join(directory, "requests.failed"))
        disrupt.stop()

        record = _Archive("record")
        self.addCleanup(record.stop)
        config["pacs"]["port"] = record.port
        second_error = _run_batch(config)
        requested = set(record.requested)

        missing = set(uids) - completed - failed
        omitted = (set(uids) - completed) - requested
        problems = []
        if missing:
            problems.append(
                f"studies in neither requests.completed nor requests.failed: {sorted(missing)}"
            )
        if error is not None:
            problems.append(f"interrupted retry raised {error!r} instead of returning")
        if second_error is not None:
            problems.append(f"following retry raised {second_error!r}")
        if omitted:
            problems.append(
                "following retry did not send studies that were not completed: "
                f"{sorted(omitted)}; sent {sorted(requested)}"
            )
        self.assertFalse(problems, "\n".join(problems))

    def test_cmove_retry_keeps_studies_when_archive_aborts(self):
        self._assert_retry_survives("c-move", threads=1, count=3)

    def test_cfind_retry_keeps_studies_when_archive_aborts(self):
        self._assert_retry_survives("c-find", threads=1, count=3)

    def test_cmove_retry_keeps_studies_held_by_other_threads(self):
        self._assert_retry_survives("c-move", threads=2, count=4)


if __name__ == "__main__":
    unittest.main()
