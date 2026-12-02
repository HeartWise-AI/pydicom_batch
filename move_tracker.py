"""Attribute objects committed by the local storage SCP to the C-MOVE that requested them.

The archive's NumberOfCompletedSuboperations is chosen by the peer. A move counts as
retrieved only from objects this process received for it and finished writing.
"""
import threading

_LEVEL_KEYS = {
    'PATIENT': ('PatientID',),
    'STUDY': ('StudyInstanceUID',),
    'SERIES': ('StudyInstanceUID', 'SeriesInstanceUID'),
    'IMAGE': ('StudyInstanceUID', 'SeriesInstanceUID', 'SOPInstanceUID'),
}
_ALL_KEYS = ('PatientID', 'StudyInstanceUID', 'SeriesInstanceUID', 'SOPInstanceUID')


def _values(value):
    if value is None:
        return set()
    if isinstance(value, str):
        return {value}
    return {str(v) for v in value}


def _match_keys(identifier):
    """Keys with specific (non-wildcard) values the stored objects must carry."""
    level = str(identifier.get('QueryRetrieveLevel', '')).upper()
    keys = {}
    for keyword in _LEVEL_KEYS.get(level, _ALL_KEYS):
        values = _values(identifier.get(keyword))
        if values and all(v and '*' not in v and '?' not in v for v in values):
            keys[keyword] = frozenset(values)
    return keys


class Move(object):
    def __init__(self, keys):
        self.keys = keys
        self.pending = 0
        self.committed = 0

    def matches(self, dataset):
        return all(str(dataset.get(keyword, '')) in values for keyword, values in self.keys.items())


class MoveTracker(object):
    def __init__(self):
        self._cond = threading.Condition()
        self._active = set()

    def begin(self, identifier):
        move = Move(_match_keys(identifier))
        with self._cond:
            self._active.add(move)
        return move

    def end(self, move):
        with self._cond:
            self._active.discard(move)

    def receive(self, dataset):
        """Register a received object with every active move it belongs to; returns those moves."""
        with self._cond:
            moves = [move for move in self._active if move.matches(dataset)]
            for move in moves:
                move.pending += 1
        return moves

    def resolve(self, moves, committed):
        with self._cond:
            for move in moves:
                move.pending -= 1
                if committed:
                    move.committed += 1
            self._cond.notify_all()

    def wait_committed(self, move):
        """Block until one object of the move is written or none is left in flight; returns the committed count."""
        with self._cond:
            self._cond.wait_for(lambda: move.committed > 0 or move.pending == 0)
            return move.committed


move_tracker = MoveTracker()
