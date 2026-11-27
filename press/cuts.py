"""Actual cutting first-execution records (one per original sheet)."""
import json
from dataclasses import dataclass

from feed.split import PARTS
from press.handoffs import Handoff, SPLIT, WHOLE, load_completed_sheet
from workshop_db import initialize_schema, pack_json, transaction
from workshop_http import Problem


SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS cuts (
        cut_id INTEGER PRIMARY KEY,
        sheet_id TEXT NOT NULL UNIQUE REFERENCES sheets(sheet_id),
        issue_id INTEGER NOT NULL,
        request_id TEXT NOT NULL UNIQUE,
        parts TEXT NOT NULL
    )''',
)


def part_identifier(sheet_id, part):
    return f'{sheet_id}-{part}'


def build_parts(sheet_id, split):
    return {
        side: {
            'part_id': part_identifier(sheet_id, side),
            'regions': list(split[side]),
        }
        for side in PARTS
    }


@dataclass(frozen=True)
class Cut:
    cut_id: int
    sheet_id: str
    issue_id: int
    request_id: str
    parts: dict

    def document(self):
        return {
            'cut_id': self.cut_id,
            'sheet_id': self.sheet_id,
            'issue_id': self.issue_id,
            'request_id': self.request_id,
            'parts': self.parts,
        }

    @classmethod
    def from_row(cls, row):
        return cls(row['cut_id'], row['sheet_id'], row['issue_id'],
                   row['request_id'], json.loads(row['parts']))


class CutRepository:
    def __init__(self, path):
        self.path = path

    def initialize(self):
        initialize_schema(self.path, SCHEMA)

    def insert(self, connection, sheet_id, issue_id, request_id, parts):
        cursor = connection.execute(
            'INSERT INTO cuts (sheet_id, issue_id, request_id, parts) VALUES (?, ?, ?, ?)',
            (sheet_id, issue_id, request_id, pack_json(parts)),
        )
        cut_id = cursor.lastrowid
        return Cut(cut_id, sheet_id, issue_id, request_id, parts)

    def read(self, connection, cut_id):
        row = connection.execute('SELECT * FROM cuts WHERE cut_id = ?', (cut_id,)).fetchone()
        return None if row is None else Cut.from_row(row)

    def find_by_request(self, connection, request_id):
        row = connection.execute('SELECT * FROM cuts WHERE request_id = ?', (request_id,)).fetchone()
        return None if row is None else Cut.from_row(row)

    def find_for_sheet(self, connection, sheet_id):
        row = connection.execute('SELECT * FROM cuts WHERE sheet_id = ?', (sheet_id,)).fetchone()
        return None if row is None else Cut.from_row(row)

    def get_cut(self, cut_id):
        with transaction(self.path) as connection:
            cut = self.read(connection, cut_id)
        if cut is None:
            raise Problem(404, 'cut_not_found', cut_id=cut_id)
        return cut


def execute_cut(cuts: CutRepository, handoffs, feed, impressions, sheet_id, request_id):
    with transaction(cuts.path, write=True) as connection:
        # Idempotent replay by cut request number wins over current paper state.
        prior = cuts.find_by_request(connection, request_id)
        if prior is not None:
            if prior.sheet_id != sheet_id:
                raise Problem(409, 'request_id_mismatch', request_id=request_id,
                              sheet_id=sheet_id, original_sheet_id=prior.sheet_id)
            return prior, False

        binding, _facts = load_completed_sheet(connection, feed, impressions, sheet_id)
        if binding.split is None:
            raise Problem(409, 'split_not_selected', sheet_id=sheet_id)

        existing_cut = cuts.find_for_sheet(connection, sheet_id)
        if existing_cut is not None:
            raise Problem(409, 'cut_already_recorded', sheet_id=sheet_id,
                          cut_id=existing_cut.cut_id)

        decision = handoffs.get(connection, sheet_id)
        if decision is not None and decision.kind == WHOLE:
            raise Problem(409, 'handoff_conflict', sheet_id=sheet_id,
                          handoff=WHOLE, request_id=decision.request_id)

        parts = build_parts(sheet_id, binding.split)
        cut = cuts.insert(connection, sheet_id, binding.layout.issue_id, request_id, parts)
        if decision is None:
            handoffs.insert(connection, Handoff(sheet_id, SPLIT, request_id, cut.cut_id))
        else:
            handoffs.attach_cut(connection, sheet_id, request_id, cut.cut_id)
        return cut, True
