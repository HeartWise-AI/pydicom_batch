"""Pending C-FIND matches must be capped before they are kept.

A study query writes every pending identifier into the spreadsheet and
loads that spreadsheet again for a later retrieval. The limits below are
the ones that stop that:

- at most 5000 pending matches in one C-FIND response (the limit already
  named in send_find)
- at most 4096 characters in each returned field

A match or a saved cell past either limit must abort with ValueError
before that value is stored. The log line must contain
"archive response rejected" and both the limit and the count that exceeded
it. Matches and cells at the limit are kept. The pending-match cap is per
C-FIND response: date chunks are appended into one spreadsheet, so loading
that file is limited by field size only.
"""

import csv
import logging
import threading
from pathlib import Path

import pytest
from pydicom.dataset import Dataset
from pynetdicom import AE, evt
from pynetdicom.sop_class import StudyRootQueryRetrieveInformationModelFind

from scu import (
    SCU,
    create_requests,
    dict_to_csv,
    failed_requests,
    request_from_csv,
)

MAX_PENDING_MATCHES = 5000
MAX_FIELD_CHARACTERS = 4096
REJECTED = "archive response rejected"
ELEMENTS = [
    "PatientID=*",
    "StudyDate=*",
    "PatientName=*",
    "AccessionNumber=*",
    "StudyInstanceUID=*",
    "StudyDescription=*",
    "ModalitiesInStudy=XA",
    "QueryRetrieveLevel=STUDY",
]


class _Log:
    def __init__(self):
        self.messages = []
        self._handler = logging.Handler()
        self._handler.emit = lambda record: self.messages.append(record.getMessage())
        self._logger = logging.getLogger("pydicom_batch")
        self._level = self._logger.level

    def __enter__(self):
        self._logger.addHandler(self._handler)
        self._logger.setLevel(logging.DEBUG)
        return self

    def __exit__(self, exc_type, exc, tb):
        self._logger.removeHandler(self._handler)
        self._logger.setLevel(self._level)

    @property
    def text(self):
        return "\n".join(self.messages)


def _identifier(index, **overrides):
    values = {
        "PatientID": "P",
        "StudyDate": "20240101",
        "PatientName": "N",
        "AccessionNumber": "A",
        "StudyInstanceUID": f"9.{index}.9",
        "StudyDescription": "study",
        "ModalitiesInStudy": "XA",
        "QueryRetrieveLevel": "STUDY",
    }
    values.update(overrides)
    dataset = Dataset()
    for keyword, value in values.items():
        setattr(dataset, keyword, value)
    return dataset


def _config(directory, port, elements=None):
    return {
        "pacs": {"hostname": "127.0.0.1", "port": port, "aet": "PACS_AET"},
        "local": {"aet": "MY_AET", "port": 0},
        "request": {
            "type": "c-find",
            "model": "study",
            "threads": 1,
            "throttle_time": 0,
            "elements": list(elements or ELEMENTS),
        },
        "output": {"directory": str(directory), "database_file": "database.csv"},
    }


def _request(config):
    return {
        "type": "c-find",
        "model": "study",
        "elements": list(config["request"]["elements"]),
        "throttle_time": 0,
        "threads": 1,
    }


def _run_find(directory, responses, dimse_timeout=30, filter_enabled=False):
    def handle_find(event):
        yield from responses()

    server = AE(ae_title="PACS_AET")
    server.add_supported_context(StudyRootQueryRetrieveInformationModelFind)
    listener = server.start_server(
        ("127.0.0.1", 0),
        block=False,
        evt_handlers=[(evt.EVT_C_FIND, handle_find)],
    )
    config = _config(directory, listener.server_address[1])
    if filter_enabled:
        config["request"]["description_filter"] = {
            "enabled": True,
            "study_description": ["ZZZFILTER"],
            "series_description": [],
        }
    client = SCU(config)
    client.ae.acse_timeout = 10
    client.ae.dimse_timeout = dimse_timeout
    client.ae.network_timeout = 10
    client.pbar = None
    client.pbar_lock = threading.Lock()
    association = client.establish_association()
    if not association.is_established:
        listener.shutdown()
        raise AssertionError("study query did not associate to the answering peer")
    client.association = association
    caught = None
    with _Log() as captured:
        try:
            client.send_find(_request(config))
        except Exception as exc:  # noqa: BLE001
            caught = exc
    try:
        association.abort()
    except Exception:  # noqa: BLE001, S110
        pass
    listener.shutdown()
    database = Path(directory) / "database.csv"
    stored = database.read_text(encoding="utf-8") if database.exists() else ""
    completed = (Path(directory) / "requests.completed").exists()
    return caught, stored, completed, captured.text


def _assert_rejected(caught, stored, completed, log, absent, limit, observed):
    problems = []
    if not isinstance(caught, ValueError):
        problems.append(f"query did not abort with ValueError ({caught!r})")
    if completed:
        problems.append("query was recorded as completed")
    if absent in stored:
        problems.append("value past the cap was written")
    if REJECTED not in log or str(limit) not in log or str(observed) not in log:
        problems.append(f"rejection log missing limit and count: {log!r}")
    if problems:
        raise AssertionError("; ".join(problems))


def test_small_pending_matches_are_stored(tmp_path):
    def responses():
        yield 0xFF01, _identifier(1)
        yield 0xFF00, _identifier(2)

    caught, stored, completed, log = _run_find(tmp_path, responses)
    if caught is not None:
        raise AssertionError(f"query within the cap aborted: {caught!r}")
    if not completed:
        raise AssertionError("query within the cap was not recorded as completed")
    if "9.1.9" not in stored or "9.2.9" not in stored:
        raise AssertionError("pending matches within the cap were not stored")
    if REJECTED in log:
        raise AssertionError("query within the cap was logged as rejected")


def test_field_at_limit_is_stored(tmp_path):
    value = "C" * MAX_FIELD_CHARACTERS

    def responses():
        yield 0xFF00, _identifier(1, StudyDescription=value)

    caught, stored, completed, log = _run_find(tmp_path, responses)
    if caught is not None or not completed or value not in stored or REJECTED in log:
        raise AssertionError("field at the size cap was not kept")


def test_oversized_field_aborts_before_it_is_stored(tmp_path):
    value = "B" * 200000 + "HUGE_FIELD"

    def responses():
        yield 0xFF00, _identifier(1, StudyDescription=value)

    caught, stored, completed, log = _run_find(tmp_path, responses)
    _assert_rejected(
        caught, stored, completed, log, "HUGE_FIELD", MAX_FIELD_CHARACTERS, len(value)
    )
    if "9.1.9" in stored:
        raise AssertionError("match carrying the oversized field was written")


def test_field_one_past_the_limit_aborts(tmp_path):
    value = "C" * MAX_FIELD_CHARACTERS + "X"

    def responses():
        yield 0xFF00, _identifier(7, StudyDescription=value)

    caught, stored, completed, log = _run_find(tmp_path, responses)
    _assert_rejected(
        caught, stored, completed, log, "9.7.9", MAX_FIELD_CHARACTERS, len(value)
    )


def test_oversized_patient_name_aborts(tmp_path):
    value = "N" * (MAX_FIELD_CHARACTERS + 1)

    def responses():
        yield 0xFF00, _identifier(8, PatientName=value)

    caught, stored, completed, log = _run_find(tmp_path, responses)
    _assert_rejected(
        caught, stored, completed, log, "9.8.9", MAX_FIELD_CHARACTERS, len(value)
    )


def test_oversized_field_aborts_when_a_description_filter_would_drop_it(tmp_path):
    value = "D" * (MAX_FIELD_CHARACTERS + 1)

    def responses():
        yield 0xFF00, _identifier(3, StudyDescription=value)

    caught, stored, completed, log = _run_find(tmp_path, responses, filter_enabled=True)
    _assert_rejected(
        caught, stored, completed, log, "9.3.9", MAX_FIELD_CHARACTERS, len(value)
    )


def test_five_thousand_pending_matches_are_stored(tmp_path):
    def responses():
        for index in range(1, MAX_PENDING_MATCHES + 1):
            yield 0xFF00, _identifier(index)

    caught, stored, completed, log = _run_find(tmp_path, responses)
    if caught is not None or not completed or REJECTED in log:
        raise AssertionError(f"query at the match cap did not complete: {caught!r}")
    if "9.1.9" not in stored or "9.5000.9" not in stored:
        raise AssertionError("matches at the count cap were not stored")


def test_match_past_the_count_cap_is_not_stored(tmp_path):
    def responses():
        for index in range(1, MAX_PENDING_MATCHES + 2):
            yield 0xFF00, _identifier(index)

    caught, stored, completed, log = _run_find(tmp_path, responses)
    _assert_rejected(
        caught,
        stored,
        completed,
        log,
        "9.5001.9",
        MAX_PENDING_MATCHES,
        MAX_PENDING_MATCHES + 1,
    )
    if "9.5000.9" not in stored:
        raise AssertionError("matches under the count cap were discarded")


def test_pending_matches_without_a_final_status_abort_at_the_cap(tmp_path):
    # The peer sends one match past the cap and then does not finish the
    # response. The client has to abort on the count, not on a final status.
    hold = threading.Event()

    def responses():
        for index in range(1, MAX_PENDING_MATCHES + 2):
            yield 0xFF00, _identifier(index)
        hold.wait(20)

    try:
        caught, stored, completed, log = _run_find(tmp_path, responses, dimse_timeout=8)
    finally:
        hold.set()
    _assert_rejected(
        caught,
        stored,
        completed,
        log,
        "9.5001.9",
        MAX_PENDING_MATCHES,
        MAX_PENDING_MATCHES + 1,
    )


def _batch_config(directory, batch_path):
    return {
        "request": {
            "type": "c-move",
            "model": "study",
            "threads": 1,
            "throttle_time": 0,
            "elements": [
                "PatientID=*",
                "StudyInstanceUID=*",
                "StudyDescription=*",
                "QueryRetrieveLevel=STUDY",
            ],
            "elements_batch_file": str(batch_path),
        },
        "output": {"directory": str(directory)},
    }


def _write_batch(path, description):
    path.write_text(
        "PatientID,StudyDate,StudyDescription,StudyInstanceUID\n"
        f"P,20240101,{description},1.2.3.4\n",
        encoding="utf-8",
    )


def test_saved_spreadsheet_field_at_limit_is_loaded(tmp_path):
    batch = tmp_path / "database.csv"
    value = "E" * MAX_FIELD_CHARACTERS
    _write_batch(batch, value)
    out = tmp_path / "out"
    out.mkdir()
    requests = create_requests(_batch_config(out, batch))
    stored = (out / "requests.whole").read_text(encoding="utf-8")
    loaded = " ".join(requests[0]["elements"])
    if value not in loaded or value not in stored:
        raise AssertionError("saved field at the size cap was not loaded")


def test_saved_spreadsheet_rejects_oversized_field_without_replacing_requests(tmp_path):
    batch = tmp_path / "database.csv"
    value = "E" * MAX_FIELD_CHARACTERS + "LOADED"
    _write_batch(batch, value)
    out = tmp_path / "out"
    out.mkdir()
    whole = out / "requests.whole"
    whole.write_text("keep\n", encoding="utf-8")
    with _Log() as captured, pytest.raises(ValueError):
        create_requests(_batch_config(out, batch))
    if whole.read_text(encoding="utf-8") != "keep\n":
        raise AssertionError(
            "tracking file was replaced before the saved field was rejected"
        )
    if "LOADED" in whole.read_text(encoding="utf-8"):
        raise AssertionError("oversized saved field was written into the tracking file")
    if (
        REJECTED not in captured.text
        or str(MAX_FIELD_CHARACTERS) not in captured.text
        or str(len(value)) not in captured.text
    ):
        raise AssertionError(f"load rejection was not logged: {captured.text!r}")


def test_request_reload_rejects_oversized_field(tmp_path):
    path = tmp_path / "requests.csv"
    value = "F" * (MAX_FIELD_CHARACTERS + 1)
    path.write_text(f"StudyDescription\n{value}\n", encoding="utf-8")
    with _Log() as captured, pytest.raises(ValueError):
        request_from_csv(str(path))
    if not path.exists():
        raise AssertionError("reload deleted the spreadsheet while rejecting it")
    if (
        REJECTED not in captured.text
        or str(MAX_FIELD_CHARACTERS) not in captured.text
        or str(len(value)) not in captured.text
    ):
        raise AssertionError(f"reload rejection was not logged: {captured.text!r}")


def test_failed_request_reload_keeps_the_file_when_a_field_is_oversized(tmp_path):
    request = {
        "elements": [
            "PatientID=P",
            "StudyInstanceUID=1.2.3.4",
            "StudyDescription=" + ("G" * (MAX_FIELD_CHARACTERS + 1)),
            "QueryRetrieveLevel=STUDY",
        ],
        "throttle_time": 0,
        "threads": 1,
        "type": "c-move",
        "model": "study",
    }
    failed = tmp_path / "requests.failed"
    dict_to_csv(request, str(failed), request.keys())
    original = failed.read_text(encoding="utf-8")
    with failed.open(newline="", encoding="utf-8") as handle:
        saved = next(csv.DictReader(handle))
    observed = max(len(cell) for cell in saved.values())
    config = {"output": {"directory": str(tmp_path)}, "request": {}}
    with _Log() as captured, pytest.raises(ValueError):
        failed_requests(config)
    if failed.read_text(encoding="utf-8") != original:
        raise AssertionError(
            "failed-request file changed before the oversized field was rejected"
        )
    if (
        REJECTED not in captured.text
        or str(MAX_FIELD_CHARACTERS) not in captured.text
        or str(observed) not in captured.text
    ):
        raise AssertionError(
            f"failed-request rejection was not logged: {captured.text!r}"
        )


def test_request_reload_keeps_a_field_at_the_limit(tmp_path):
    path = tmp_path / "requests.csv"
    value = "F" * MAX_FIELD_CHARACTERS
    path.write_text(f"StudyDescription\n{value}\n", encoding="utf-8")
    rows = request_from_csv(str(path))
    if rows[0]["StudyDescription"] != value:
        raise AssertionError("reload dropped a field at the size cap")
