"""Parallel query and retrieve exports must keep every study row.

The shipped configuration runs several threads, and each thread appends archive
matches to one spreadsheet. While that file is still missing, those threads all
take the create path and open it for writing. These tests hold every such
writer inside that existence check, then inside the write-mode open, and let a
later open truncate only after an earlier writer has closed. A second existence
check still sees a missing file, because nothing creates it until every
participant has finished its checks and entered the write-mode open.

The tests fail while that truncate can drop rows.

C-MOVE success (requests.completed after a storage association reports a moved
image) and the C-MOVE exception handler also append through the same helper.
Those two call sites are not driven here. requests.whole is written from one
thread before the pool starts.
"""

import ast
import csv
import datetime
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

import yaml
from pydicom.dataset import Dataset
from pynetdicom import AE, evt
from pynetdicom.sop_class import (
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelMove,
    Verification,
)

import scu

TEMPLATE = os.path.join(os.path.dirname(__file__), "..", "config", "dicom-template.yml")
# How long a writer waits for the rest of its cohort. A lone existence check
# (the pre-pass that deletes an old failure list) must give up before the pool
# starts, without breaking the later cohort.
COHORT_SECONDS = 5


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def shipped_threads():
    with open(TEMPLATE) as handle:
        document = yaml.safe_load(handle)
    return document["c-find"]["threads"], document["c-move"]["threads"]


def study_date_range(windows):
    start = datetime.date(2024, 1, 1)
    end = start + datetime.timedelta(days=5 * windows - 1)
    return f"{start:%Y%m%d}-{end:%Y%m%d}"


def uid_for(key):
    return f"1.2.840.99999.10.{key}"


def dates_in(rows):
    found = set()
    for row in rows:
        elements = row["elements"]
        if isinstance(elements, str):
            elements = ast.literal_eval(elements)
        for element in elements:
            if element.startswith("StudyDate="):
                found.add(element.split("=", 1)[1])
    return found


def uids_in_requests(requests):
    found = set()
    for request in requests:
        for element in request["elements"]:
            if element.startswith("StudyInstanceUID="):
                found.add(element.split("=", 1)[1])
    return found


def element_requests(rows):
    requests = []
    for row in rows:
        elements = row["elements"]
        if isinstance(elements, str):
            elements = ast.literal_eval(elements)
        requests.append({"elements": elements})
    return requests


class _NotifyClose:
    def __init__(self, handle, notify):
        self._handle = handle
        self._notify = notify

    def __enter__(self):
        return self._handle.__enter__()

    def __exit__(self, exc_type, exc, tb):
        try:
            return self._handle.__exit__(exc_type, exc, tb)
        finally:
            self._notify()


class _Cohort:
    def __init__(self, parties, cond):
        self.parties = parties
        self.cond = cond
        self.waiters = 0
        self.generation = 0

    def join(self):
        with self.cond:
            self.waiters += 1
            generation = self.generation
            if self.waiters >= self.parties:
                self.generation += 1
                self.waiters = 0
                self.cond.notify_all()
                return True
            end = time.monotonic() + COHORT_SECONDS
            while self.generation == generation and time.monotonic() < end:
                self.cond.wait(timeout=0.05)
            if self.generation != generation:
                return True
            self.waiters -= 1
            return False


class _FileGate:
    """Gather writers that observed a missing file, then truncate in order."""

    def __init__(self, parties):
        self.cond = threading.Condition()
        self.missing = _Cohort(parties, self.cond)
        self.opening = _Cohort(parties, self.cond)
        self.next_order = 0
        self.closed = 0
        self.write_opens = 0

    def on_missing(self):
        self.missing.join()

    def open_write(self, real_open, path, mode, *args, **kwargs):
        if not self.opening.join():
            return real_open(path, mode, *args, **kwargs)
        with self.cond:
            order = self.next_order
            self.next_order += 1
            self.write_opens += 1
        if order:
            with self.cond:
                end = time.monotonic() + COHORT_SECONDS
                while self.closed < order and time.monotonic() < end:
                    self.cond.wait(timeout=0.05)
        handle = real_open(path, mode, *args, **kwargs)

        def notify():
            with self.cond:
                self.closed += 1
                self.cond.notify_all()

        return _NotifyClose(handle, notify)


class CreationScheduler:
    def __init__(self, paths, parties):
        self.real_exists = os.path.exists
        self.real_open = open
        self.gates = {os.path.abspath(path): _FileGate(parties) for path in paths}
        self._patches = [
            mock.patch("os.path.exists", self.exists),
            mock.patch("builtins.open", self.open),
        ]

    def __enter__(self):
        for patch in self._patches:
            patch.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        for patch in self._patches:
            patch.stop()
        return False

    def exists(self, path):
        result = self.real_exists(path)
        if result or not isinstance(path, (str, os.PathLike)):
            return result
        gate = self.gates.get(os.path.abspath(path))
        if gate is not None:
            gate.on_missing()
        return result

    def open(self, file, mode="r", *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and mode == "w":
            gate = self.gates.get(os.path.abspath(file))
            if gate is not None:
                return gate.open_write(self.real_open, file, mode, *args, **kwargs)
        return self.real_open(file, mode, *args, **kwargs)

    def write_opens(self, path):
        return self.gates[os.path.abspath(path)].write_opens


class Archive:
    def __init__(self, contexts, handler):
        self.ae = AE(ae_title="ARCHIVE")
        self.ae.maximum_associations = 32
        for context in contexts:
            self.ae.add_supported_context(context)
        self.ae.add_supported_context(Verification)
        self.port = free_port()
        self.ae.start_server(
            ("127.0.0.1", self.port),
            block=False,
            evt_handlers=handler,
        )

    def stop(self):
        self.ae.shutdown()


def batch_config(directory, operation, threads, elements, batch_file=None):
    request = {
        "type": operation,
        "model": "study",
        "threads": threads,
        "throttle_time": 0,
        "elements": elements,
    }
    if batch_file is not None:
        request["elements_batch_file"] = batch_file
    return {
        "local": {"aet": "BATCH_SCU", "port": free_port()},
        "pacs": {"hostname": "127.0.0.1", "port": 0, "aet": "ARCHIVE"},
        "request": request,
        "output": {"directory": directory, "database_file": "database.csv"},
    }


class SpreadsheetCreationRaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        find_threads, move_threads = shipped_threads()
        cls.find_threads = find_threads
        cls.move_threads = move_threads

    def test_shipped_thread_count_is_parallel(self):
        self.assertEqual(8, self.find_threads)
        self.assertEqual(8, self.move_threads)

    def test_parallel_cfind_keeps_every_match_for_retrieval(self):
        threads = self.find_threads
        date_range = study_date_range(threads)
        windows = scu.split_date_range(date_range)
        self.assertEqual(threads, len(windows))
        expected_uids = {uid_for(window[:8]) for window in windows}
        received = []
        received_lock = threading.Lock()

        def handle_find(event):
            study_date = str(event.identifier.StudyDate)
            with received_lock:
                received.append(study_date)
            identifier = Dataset()
            identifier.PatientID = "SYN" + study_date[:8]
            identifier.StudyInstanceUID = uid_for(study_date[:8])
            identifier.AccessionNumber = "SYNACC" + study_date[:8]
            identifier.StudyDate = study_date[:8]
            identifier.QueryRetrieveLevel = "STUDY"
            yield 0xFF00, identifier

        with tempfile.TemporaryDirectory() as directory:
            config = batch_config(
                directory,
                "c-find",
                threads,
                [
                    "PatientID=*",
                    "StudyInstanceUID=*",
                    "AccessionNumber=*",
                    f"StudyDate={date_range}",
                    "QueryRetrieveLevel=STUDY",
                ],
            )
            database = os.path.join(directory, "database.csv")
            completed = os.path.join(directory, "requests.completed")
            archive = Archive(
                [StudyRootQueryRetrieveInformationModelFind],
                [(evt.EVT_C_FIND, handle_find)],
            )
            config["pacs"]["port"] = archive.port
            try:
                with CreationScheduler([database, completed], threads) as scheduler:
                    scu.process_request_batch(config)
                database_opens = scheduler.write_opens(database)
                completed_opens = scheduler.write_opens(completed)
            finally:
                archive.stop()

            self.assertEqual(threads, len(received))
            saved = {row["StudyInstanceUID"] for row in scu.request_from_csv(database)}
            with self.subTest(export="query spreadsheet"):
                self.assertEqual(
                    expected_uids,
                    saved,
                    f"kept {sorted(saved)} of {sorted(expected_uids)} "
                    f"after {database_opens} write-mode opens",
                )

            move_dir = os.path.join(directory, "move")
            os.makedirs(move_dir)
            move_config = batch_config(
                move_dir,
                "c-move",
                self.move_threads,
                [
                    "PatientID=*",
                    "StudyInstanceUID=*",
                    "AccessionNumber=*",
                    "StudyDate=*",
                    "QueryRetrieveLevel=STUDY",
                ],
                batch_file=database,
            )
            move_requests = scu.create_requests(move_config)
            with self.subTest(export="retrieval requests"):
                self.assertEqual(expected_uids, uids_in_requests(move_requests))
            with self.subTest(export="completed queries"):
                completed_dates = dates_in(scu.request_from_csv(completed))
                self.assertEqual(
                    set(windows),
                    completed_dates,
                    f"kept {sorted(completed_dates)} of {sorted(windows)} "
                    f"after {completed_opens} write-mode opens",
                )

    def test_parallel_cfind_keeps_every_failed_query_for_retry(self):
        threads = self.find_threads
        date_range = study_date_range(threads)
        windows = scu.split_date_range(date_range)
        received = []
        received_lock = threading.Lock()

        def handle_find(event):
            with received_lock:
                received.append(str(event.identifier.StudyDate))
            yield 0xC000, None

        with tempfile.TemporaryDirectory() as directory:
            config = batch_config(
                directory,
                "c-find",
                threads,
                [
                    "PatientID=*",
                    "StudyInstanceUID=*",
                    "AccessionNumber=*",
                    f"StudyDate={date_range}",
                    "QueryRetrieveLevel=STUDY",
                ],
            )
            failed = os.path.join(directory, "requests.failed")
            archive = Archive(
                [StudyRootQueryRetrieveInformationModelFind],
                [(evt.EVT_C_FIND, handle_find)],
            )
            config["pacs"]["port"] = archive.port
            try:
                with CreationScheduler([failed], threads) as scheduler:
                    scu.process_request_batch(config)
                failed_opens = scheduler.write_opens(failed)
            finally:
                archive.stop()

            self.assertEqual(threads, len(received))
            saved = dates_in(scu.request_from_csv(failed))
            with self.subTest(export="failure list"):
                self.assertEqual(
                    set(windows),
                    saved,
                    f"kept {sorted(saved)} of {sorted(windows)} "
                    f"after {failed_opens} write-mode opens",
                )
            with self.subTest(export="retry"):
                self.assertEqual(set(windows), dates_in(scu.failed_requests(config)))

    def test_parallel_cmove_keeps_every_failed_move_for_retry(self):
        threads = self.move_threads
        expected = {uid_for(index) for index in range(threads)}
        received = []
        received_lock = threading.Lock()

        def handle_move(event):
            with received_lock:
                received.append(str(event.identifier.StudyInstanceUID))
            yield ("127.0.0.1", 104)
            yield 0

        with tempfile.TemporaryDirectory() as directory:
            batch_path = os.path.join(directory, "studies.csv")
            fieldnames = [
                "AccessionNumber",
                "PatientID",
                "QueryRetrieveLevel",
                "StudyDate",
                "StudyInstanceUID",
            ]
            with open(batch_path, "w", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fieldnames)
                writer.writeheader()
                for index in range(threads):
                    writer.writerow(
                        {
                            "AccessionNumber": f"SYNACC{index}",
                            "PatientID": f"SYN{index}",
                            "QueryRetrieveLevel": "STUDY",
                            "StudyDate": "20240101",
                            "StudyInstanceUID": uid_for(index),
                        }
                    )

            move_dir = os.path.join(directory, "move")
            os.makedirs(move_dir)
            config = batch_config(
                move_dir,
                "c-move",
                threads,
                [
                    "PatientID=*",
                    "StudyInstanceUID=*",
                    "AccessionNumber=*",
                    "StudyDate=*",
                    "QueryRetrieveLevel=STUDY",
                ],
                batch_file=batch_path,
            )
            database = os.path.join(move_dir, "database.csv")
            failed = os.path.join(move_dir, "requests.failed")
            archive = Archive(
                [StudyRootQueryRetrieveInformationModelMove],
                [(evt.EVT_C_MOVE, handle_move)],
            )
            config["pacs"]["port"] = archive.port
            try:
                with CreationScheduler([database, failed], threads) as scheduler:
                    scu.process_request_batch(config)
                database_opens = scheduler.write_opens(database)
                failed_opens = scheduler.write_opens(failed)
            finally:
                archive.stop()

            self.assertEqual(threads, len(received))
            saved = {row["StudyInstanceUID"] for row in scu.request_from_csv(database)}
            with self.subTest(export="move spreadsheet"):
                self.assertEqual(
                    expected,
                    saved,
                    f"kept {sorted(saved)} of {sorted(expected)} "
                    f"after {database_opens} write-mode opens",
                )
            failed_rows = scu.request_from_csv(failed)
            with self.subTest(export="failure list"):
                self.assertEqual(
                    expected,
                    uids_in_requests(element_requests(failed_rows)),
                    f"kept {len(failed_rows)} of {threads} "
                    f"after {failed_opens} write-mode opens",
                )
            with self.subTest(export="retry"):
                self.assertEqual(
                    expected, uids_in_requests(scu.failed_requests(config))
                )


if __name__ == "__main__":
    unittest.main()
