"""A C-FIND date range that fills the archive page is not a finished cohort.

The peer answers with more than 4500 pending matches and a final Success
status. These tests fail while that date range is stored in
requests.completed and the documented failed-request retry never asks for a
narrower range. They pass once Success is a complete cohort only at or below
that count, the retry queries a strictly smaller date range, and the study
the archive kept off the full page is in the export and on the C-MOVE list.

Study, patient, and patient/study-only find models share send_find. Series
level and a description filter use that same completion block and are not
run as separate operations. C-MOVE completion does not use this page check;
these tests cover it only as the reader of the find spreadsheet.
"""

import ast
import csv
import logging
import os
import tempfile
import threading
import warnings

import pytest
from pydicom.dataset import Dataset
from pynetdicom import AE, evt
from pynetdicom.sop_class import (
    PatientRootQueryRetrieveInformationModelFind,
    PatientStudyOnlyQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelFind,
    Verification,
)

import scu

# send_find logs the 5000-result archive limit once the pending count exceeds 4500.
PAGE_SIGNAL = 4500
OPERATOR_RANGE = "20200101-20200120"
CAPPED_RANGE = "20200101-20200105"
FAILED_RANGE = "20200106-20200110"
SMALL_RANGE = "20200111-20200115"
EXACT_RANGE = "20200116-20200120"
WITHHELD_UID = "1.2.826.0.1.3680043.10.543.90001"
SMALL_UID = "1.2.826.0.1.3680043.10.543.90002"
PAGE_UID = "1.2.826.0.1.3680043.10.543.1"
EXACT_UID = "1.2.826.0.1.3680043.10.544.1"

FIND_CONTEXTS = {
    "study": StudyRootQueryRetrieveInformationModelFind,
    "patient": PatientRootQueryRetrieveInformationModelFind,
    "psonly": PatientStudyOnlyQueryRetrieveInformationModelFind,
}


def _bounds(value):
    if "-" in value:
        start, end = value.split("-", 1)
    else:
        start = end = value
    return start, end


def _proper_subinterval(value, parent):
    start, end = _bounds(value)
    parent_start, parent_end = _bounds(parent)
    if len(start) != 8 or len(end) != 8 or not start.isdigit() or not end.isdigit():
        return False
    if start > end or (start, end) == (parent_start, parent_end):
        return False
    return start >= parent_start and end <= parent_end


def _identifier(uid, patient_id, study_date):
    dataset = Dataset()
    dataset.PatientID = patient_id
    dataset.StudyDate = study_date
    dataset.PatientName = "TEST^COHORT"
    dataset.AccessionNumber = "ACC" + patient_id
    dataset.StudyInstanceUID = uid
    dataset.StudyDescription = "SYNTHETIC"
    dataset.ModalitiesInStudy = "XA"
    dataset.QueryRetrieveLevel = "STUDY"
    return dataset


def _page(root, count, study_date, patient_prefix):
    for index in range(1, count + 1):
        yield 0xFF00, _identifier(
            f"{root}.{index}",
            f"{patient_prefix}{index:04d}",
            study_date,
        )


class _Archive:
    """Peer that caps one date range, fails another, and returns the withheld study only for a narrower range."""

    def __init__(self):
        self.queries = []
        self._cap_hits = 0
        self._lock = threading.Lock()

    def handle_find(self, event):
        study_date = str(getattr(event.identifier, "StudyDate", "") or "")
        with self._lock:
            self.queries.append(study_date)
            if study_date == CAPPED_RANGE:
                self._cap_hits += 1
                cap_hits = self._cap_hits
            else:
                cap_hits = 0

        if study_date == CAPPED_RANGE:
            # Stop a same-range retry loop. A narrower range is a different query.
            if cap_hits > 3:
                yield 0xA700, None
                return
            yield from _page("1.2.826.0.1.3680043.10.543", PAGE_SIGNAL + 1, "20200101", "P")
            yield 0x0000, None
            return

        if study_date == EXACT_RANGE:
            yield from _page("1.2.826.0.1.3680043.10.544", PAGE_SIGNAL, "20200116", "E")
            yield 0x0000, None
            return

        if study_date == FAILED_RANGE:
            yield 0xA700, None
            return

        if study_date == SMALL_RANGE:
            yield 0xFF00, _identifier(SMALL_UID, "PSMALL", "20200111")
            yield 0x0000, None
            return

        if _proper_subinterval(study_date, CAPPED_RANGE):
            start, end = _bounds(study_date)
            if start <= "20200103" <= end:
                yield 0xFF00, _identifier(WITHHELD_UID, "PHELD", "20200103")
            yield 0x0000, None
            return

        if _proper_subinterval(study_date, EXACT_RANGE):
            yield 0x0000, None
            return

        yield 0x0000, None


def _dates(path):
    if not os.path.exists(path):
        return []
    found = []
    for request in scu.request_from_csv(path):
        for element in ast.literal_eval(request["elements"]):
            if element.startswith("StudyDate="):
                found.append(element.split("=", 1)[1])
    return found


def _uids(path):
    with open(path, newline="") as handle:
        return {row["StudyInstanceUID"] for row in csv.DictReader(handle)}


def _move_uids(spreadsheet, model):
    directory = tempfile.mkdtemp()
    config = {
        "pacs": {"hostname": "127.0.0.1", "port": 104, "aet": "PACS_AET"},
        "local": {"aet": "MY_AET", "port": 11113},
        "schedule": {
            "enabled": False,
            "start_time": "00:00",
            "end_time": "23:59",
            "timezone": "UTC",
        },
        "request": {
            "type": "c-move",
            "threads": 1,
            "throttle_time": 0,
            "model": model,
            "elements_batch_file": spreadsheet,
            "elements": ["PatientID=*", "StudyInstanceUID=*", "QueryRetrieveLevel=STUDY"],
        },
        "output": {"directory": directory, "database_file": "move.csv"},
    }
    uids = set()
    for request in scu.create_requests(config):
        for element in request["elements"]:
            if element.startswith("StudyInstanceUID="):
                uids.add(element.split("=", 1)[1])
    return uids


def _run_cohort(model):
    warnings.filterwarnings(
        "ignore",
        message="Invalid value for VR UI",
        module="pydicom",
    )
    logging.disable(logging.CRITICAL)
    scu.continue_extraction = True
    archive = _Archive()
    server = AE(ae_title="PACS_AET")
    server.add_supported_context(Verification)
    for context in FIND_CONTEXTS.values():
        server.add_supported_context(context)
    listener = server.start_server(
        ("127.0.0.1", 0),
        block=False,
        evt_handlers=[(evt.EVT_C_FIND, archive.handle_find)],
    )
    directory = tempfile.mkdtemp()
    config = {
        "pacs": {"hostname": "127.0.0.1", "port": listener.server_address[1], "aet": "PACS_AET"},
        "local": {"aet": "MY_AET", "port": 11113},
        "schedule": {
            "enabled": False,
            "start_time": "00:00",
            "end_time": "23:59",
            "timezone": "UTC",
        },
        "request": {
            "type": "c-find",
            "threads": 1,
            "throttle_time": 0,
            "model": model,
            "elements": [
                "PatientID=*",
                f"StudyDate={OPERATOR_RANGE}",
                "PatientName=*",
                "AccessionNumber=*",
                "StudyInstanceUID=*",
                "StudyDescription=*",
                "ModalitiesInStudy=XA",
                "QueryRetrieveLevel=STUDY",
            ],
        },
        "output": {"directory": directory, "database_file": "studies.csv"},
    }
    try:
        # First extraction, then the documented re-run that retries requests.failed.
        scu.process_request_batch(config)
        scu.continue_extraction = True
        scu.process_request_batch(config)
        spreadsheet = os.path.join(directory, "studies.csv")
        return {
            "model": model,
            "queries": list(archive.queries),
            "completed_dates": _dates(os.path.join(directory, "requests.completed")),
            "failed_dates": _dates(os.path.join(directory, "requests.failed")),
            "spreadsheet_uids": _uids(spreadsheet),
            "move_uids": _move_uids(spreadsheet, model),
        }
    finally:
        listener.shutdown()
        logging.disable(logging.NOTSET)


@pytest.fixture(scope="module", params=["study", "patient", "psonly"])
def cohort(request):
    return _run_cohort(request.param)


def test_capped_success_is_not_a_completed_cohort(cohort):
    assert CAPPED_RANGE in cohort["queries"]
    assert PAGE_UID in cohort["spreadsheet_uids"]
    assert CAPPED_RANGE not in cohort["completed_dates"]


def test_failed_retry_queries_a_narrower_range(cohort):
    narrower = [query for query in cohort["queries"] if _proper_subinterval(query, CAPPED_RANGE)]
    assert narrower, cohort["queries"]


def test_withheld_study_reaches_the_export(cohort):
    assert WITHHELD_UID in cohort["spreadsheet_uids"]


def test_image_retrieval_includes_the_withheld_study(cohort):
    assert PAGE_UID in cohort["move_uids"]
    assert WITHHELD_UID in cohort["move_uids"]


def test_small_success_stays_completed(cohort):
    assert SMALL_RANGE in cohort["completed_dates"]
    assert SMALL_RANGE not in cohort["failed_dates"]
    assert SMALL_UID in cohort["spreadsheet_uids"]
    assert SMALL_UID in cohort["move_uids"]
    assert not any(_proper_subinterval(query, SMALL_RANGE) for query in cohort["queries"])


def test_count_at_the_page_signal_stays_completed(cohort):
    assert EXACT_RANGE in cohort["queries"]
    assert EXACT_UID in cohort["spreadsheet_uids"]
    assert EXACT_RANGE in cohort["completed_dates"]
    assert EXACT_RANGE not in cohort["failed_dates"]
    assert not any(_proper_subinterval(query, EXACT_RANGE) for query in cohort["queries"])


def test_failed_sibling_is_queried_again(cohort):
    assert cohort["queries"].count(FAILED_RANGE) >= 2
