"""Persistent exclusive handoff decision for a sheet.

The press database owns the paper, so it is the linearization point for the
whole-vs-split delivery right.  Every decisive operation runs in one
``BEGIN IMMEDIATE`` transaction and inserts at most one handoff row per sheet.
"""
from dataclasses import dataclass

from feed.sheets import SheetStatus
from press.surface import replay_surface
from workshop_db import initialize_schema, transaction
from workshop_http import Problem


SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS handoffs (
        sheet_id TEXT PRIMARY KEY REFERENCES sheets(sheet_id),
        kind TEXT NOT NULL CHECK (kind IN ('whole', 'split')),
        request_id TEXT,
        cut_id INTEGER
    )''',
    '''CREATE UNIQUE INDEX IF NOT EXISTS handoffs_whole_request_idx
       ON handoffs(request_id) WHERE kind = 'whole' AND request_id IS NOT NULL''',
)

WHOLE = 'whole'
SPLIT = 'split'
KINDS = (WHOLE, SPLIT)


@dataclass(frozen=True)
class Handoff:
    sheet_id: str
    kind: str
    request_id: str | None = None
    cut_id: int | None = None

    def document(self):
        return {
            'sheet_id': self.sheet_id,
            'kind': self.kind,
            'request_id': self.request_id,
            'cut_id': self.cut_id,
        }


class HandoffRepository:
    def __init__(self, path):
        self.path = path

    def initialize(self):
        initialize_schema(self.path, SCHEMA)

    def get(self, connection, sheet_id):
        row = connection.execute(
            'SELECT sheet_id, kind, request_id, cut_id FROM handoffs WHERE sheet_id = ?',
            (sheet_id,),
        ).fetchone()
        return None if row is None else Handoff(row['sheet_id'], row['kind'], row['request_id'], row['cut_id'])

    def find_whole_request(self, connection, request_id):
        row = connection.execute(
            "SELECT sheet_id, kind, request_id, cut_id FROM handoffs "
            "WHERE kind = 'whole' AND request_id = ?",
            (request_id,),
        ).fetchone()
        return None if row is None else Handoff(row['sheet_id'], row['kind'], row['request_id'], row['cut_id'])

    def insert(self, connection, handoff: Handoff):
        connection.execute(
            'INSERT INTO handoffs (sheet_id, kind, request_id, cut_id) VALUES (?, ?, ?, ?)',
            (handoff.sheet_id, handoff.kind, handoff.request_id, handoff.cut_id),
        )

    def attach_cut(self, connection, sheet_id, request_id, cut_id):
        connection.execute(
            "UPDATE handoffs SET kind = 'split', request_id = ?, cut_id = ? WHERE sheet_id = ?",
            (request_id, cut_id, sheet_id),
        )


def load_completed_sheet(connection, feed, impressions, sheet_id):
    """Return the mounted, exactly-printed sheet or raise a 409/404 Problem."""
    binding = feed.get_sheet(connection, sheet_id)
    if binding is None:
        raise Problem(404, 'sheet_not_found', sheet_id=sheet_id)
    if binding.status != SheetStatus.MOUNTED:
        raise Problem(409, 'sheet_not_mounted', sheet_id=sheet_id)
    facts = impressions.read_for_sheet(connection, sheet_id)
    target = tuple(binding.layout.definition.target)
    target_set = set(target)
    for position, fact in enumerate(facts, start=1):
        if (fact.sheet_id != sheet_id or fact.issue_id != binding.layout.issue_id
                or fact.sequence != position or not fact.regions):
            raise Problem(409, 'invalid_impressions', sheet_id=sheet_id)
    surface = replay_surface(target, facts)
    if any(region not in target_set or count != 1 for region, count in surface.counts):
        raise Problem(409, 'invalid_impressions', sheet_id=sheet_id)
    if surface.remaining:
        raise Problem(409, 'unfinished', sheet_id=sheet_id, remaining=list(surface.remaining))
    return binding, facts


def claim_handoff(repository: HandoffRepository, feed, impressions,
                  sheet_id, kind, request_id=None):
    with transaction(repository.path, write=True) as connection:
        existing = repository.get(connection, sheet_id)
        if existing is not None:
            if existing.kind != kind:
                raise Problem(409, 'handoff_conflict', sheet_id=sheet_id,
                              handoff=existing.kind, decided_by=existing.request_id,
                              cut_id=existing.cut_id)
            if (request_id is not None and existing.request_id is not None
                    and existing.request_id != request_id):
                raise Problem(409, 'handoff_conflict', sheet_id=sheet_id,
                              handoff=kind, request_id=existing.request_id)
            # An established decision is fixed and replays after unload too.
            return existing, False, None, ()

        binding, facts = load_completed_sheet(connection, feed, impressions, sheet_id)
        if kind == SPLIT and binding.split is None:
            raise Problem(409, 'split_not_selected', sheet_id=sheet_id)
        if kind == WHOLE and request_id is not None:
            reused = repository.find_whole_request(connection, request_id)
            if reused is not None and reused.sheet_id != sheet_id:
                raise Problem(409, 'request_id_mismatch', request_id=request_id,
                              sheet_id=sheet_id, original_sheet_id=reused.sheet_id)
        decision = Handoff(sheet_id, kind, request_id, None)
        repository.insert(connection, decision)
        return decision, True, binding, facts
