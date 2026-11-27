"""Desk-side whole retention and split-part issuance coordination.

The desk keeps its own SQLite archive.  The press remains the authority for the
exclusive handoff decision and the persistent cut first-execution.  Once a
product is archived, every same-parameter continuation is answered locally so
the press may be offline.
"""
import sqlite3

from finish.check import check_sheet
from finish.repository import ProductRepository
from press.impressions import Impression
from workshop_db import transaction
from workshop_http import Problem, read_peer


def pending(sheet_id, **details):
    return Problem(202, 'handoff_pending', sheet_id=sheet_id, **details)


def _peer_snapshot(press_url, sheet_id, *, uncertain):
    try:
        return read_peer(press_url, f'/sheets/{sheet_id}')
    except Problem as error:
        if uncertain and error.status == 502:
            raise pending(sheet_id) from error
        raise


def _parse_snapshot(sheet_id, snapshot):
    try:
        snapshot_sheet = snapshot['sheet_id']
        status = snapshot['status']
        issue_id = snapshot['issue_id']
        target = tuple(snapshot['target'])
        facts = tuple(Impression.from_document(value) for value in snapshot['impressions'])
    except (KeyError, TypeError, ValueError) as error:
        raise Problem(502, 'invalid_press_snapshot', sheet_id=sheet_id) from error
    if snapshot_sheet != sheet_id or type(issue_id) is not int or issue_id < 1:
        raise Problem(409, 'invalid_impressions', sheet_id=sheet_id)
    return status, issue_id, target, facts


def _claim_whole(press_url, sheet_id, request_id):
    try:
        read_peer(press_url, '/handoffs/claim', {
            'sheet_id': sheet_id, 'kind': 'whole', 'request_id': request_id,
        })
    except Problem as error:
        if error.status == 502:
            raise pending(sheet_id, request_id=request_id) from error
        raise


def _claim_split(press_url, sheet_id, cut_id):
    """A part request is the desk's persistent choice of split delivery."""
    try:
        read_peer(press_url, '/handoffs/claim',
                  {'sheet_id': sheet_id, 'kind': 'split'})
    except Problem as error:
        if error.status == 502:
            raise pending(sheet_id, cut_id=cut_id) from error
        raise


def issue_whole(repository: ProductRepository, press_url, sheet_id, request_id):
    if request_id is not None:
        with transaction(repository.path) as connection:
            replayed = repository.read_by_request(connection, request_id)
            if replayed is None:
                delivered = repository.read_any_for_sheet(connection, sheet_id)
            else:
                delivered = None
        if replayed is not None:
            if replayed.sheet_id != sheet_id:
                raise Problem(409, 'request_id_mismatch', request_id=request_id,
                              sheet_id=sheet_id, original_sheet_id=replayed.sheet_id)
            return replayed, False
        if delivered is not None:
            winner = 'split' if delivered.part is not None else 'whole'
            raise Problem(409, 'handoff_conflict', sheet_id=sheet_id, handoff=winner)

    snapshot = _peer_snapshot(press_url, sheet_id, uncertain=request_id is not None)
    status, issue_id, target, facts = _parse_snapshot(sheet_id, snapshot)

    if snapshot.get('split') and request_id is None:
        raise Problem(400, 'request_id_required', sheet_id=sheet_id)
    if status != 'mounted':
        raise Problem(409, 'sheet_not_mounted', sheet_id=sheet_id)
    inspection = check_sheet(sheet_id, issue_id, target, facts)
    if inspection.status == 'unfinished':
        raise Problem(409, 'unfinished', sheet_id=sheet_id,
                      remaining=list(inspection.remaining))
    if inspection.status != 'complete':
        raise Problem(409, inspection.status, sheet_id=sheet_id)

    if request_id is not None:
        _claim_whole(press_url, sheet_id, request_id)

    try:
        with transaction(repository.path, write=True) as connection:
            if request_id is not None:
                existing = repository.read_by_request(connection, request_id)
                if existing is not None:
                    if existing.sheet_id != sheet_id:
                        raise Problem(409, 'request_id_mismatch', request_id=request_id,
                                      sheet_id=sheet_id, original_sheet_id=existing.sheet_id)
                    return existing, False
            existing = repository.read_for_sheet(connection, sheet_id)
            if existing is not None:
                return existing, False
            product = repository.archive(connection, sheet_id, issue_id, facts,
                                         request_id=request_id)
            return product, True
    except sqlite3.IntegrityError:
        with transaction(repository.path) as connection:
            existing = (repository.read_by_request(connection, request_id)
                        if request_id is not None else repository.read_for_sheet(connection, sheet_id))
            if existing is not None:
                if request_id is not None and existing.sheet_id != sheet_id:
                    raise Problem(409, 'request_id_mismatch', request_id=request_id,
                                  sheet_id=sheet_id, original_sheet_id=existing.sheet_id)
                return existing, False
        raise


def _fetch_cut(press_url, sheet_id, cut_id):
    try:
        cut = read_peer(press_url, f'/cuts/{cut_id}')
    except Problem as error:
        if error.status == 502:
            raise pending(sheet_id, cut_id=cut_id) from error
        if error.status == 404:
            # Split handoff is already decided; the actual first execution is not landed.
            raise Problem(202, 'cut_pending', sheet_id=sheet_id, cut_id=cut_id) from error
        raise
    if not isinstance(cut, dict) or not isinstance(cut.get('parts'), dict):
        raise Problem(502, 'invalid_cut_delivery', cut_id=cut_id)
    if cut.get('sheet_id') != sheet_id:
        raise Problem(409, 'cut_sheet_mismatch', cut_id=cut_id, sheet_id=sheet_id,
                      cut_sheet_id=cut.get('sheet_id'))
    if cut.get('cut_id') != cut_id:
        raise Problem(502, 'invalid_cut_delivery', cut_id=cut_id)
    try:
        for side in ('left', 'right'):
            tuple(cut['parts'][side]['regions'])
    except (KeyError, TypeError) as error:
        raise Problem(502, 'invalid_cut_delivery', cut_id=cut_id) from error
    return cut


def issue_part(repository: ProductRepository, press_url, sheet_id, cut_id, part):
    with transaction(repository.path) as connection:
        existing = repository.read_part(connection, sheet_id, part)
        whole = repository.read_for_sheet(connection, sheet_id)
    if existing is not None:
        if existing.cut_id != cut_id:
            raise Problem(409, 'cut_id_mismatch', sheet_id=sheet_id, part=part,
                          cut_id=cut_id, original_cut_id=existing.cut_id)
        return existing, False
    if whole is not None:
        raise Problem(409, 'handoff_conflict', sheet_id=sheet_id, handoff='whole')

    _claim_split(press_url, sheet_id, cut_id)
    cut = _fetch_cut(press_url, sheet_id, cut_id)
    try:
        part_info = cut['parts'][part]
        part_id = part_info['part_id']
        part_regions = tuple(part_info['regions'])
    except (KeyError, TypeError) as error:
        raise Problem(502, 'invalid_cut_delivery', cut_id=cut_id) from error
    region_set = set(part_regions)

    snapshot = _peer_snapshot(press_url, sheet_id, uncertain=True)
    status, issue_id, target, facts = _parse_snapshot(sheet_id, snapshot)
    if issue_id != cut['issue_id']:
        raise Problem(409, 'cut_sheet_mismatch', sheet_id=sheet_id, cut_id=cut_id)
    inspection = check_sheet(sheet_id, issue_id, target, facts)
    if inspection.status != 'complete':
        raise Problem(409, inspection.status, sheet_id=sheet_id,
                      remaining=list(getattr(inspection, 'remaining', ())))

    part_facts = tuple(
        Impression(fact.sheet_id, fact.issue_id, fact.plate_id, fact.sequence,
                   tuple(region for region in fact.regions if region in region_set))
        for fact in facts
    )
    part_facts = tuple(fact for fact in part_facts if fact.regions)

    try:
        with transaction(repository.path, write=True) as connection:
            existing = repository.read_part(connection, sheet_id, part)
            if existing is not None:
                if existing.cut_id != cut_id:
                    raise Problem(409, 'cut_id_mismatch', sheet_id=sheet_id, part=part,
                                  cut_id=cut_id, original_cut_id=existing.cut_id)
                return existing, False
            product = repository.archive(
                connection, sheet_id, issue_id, part_facts, kind='part',
                cut_id=cut_id, part=part, part_id=part_id,
            )
            return product, True
    except sqlite3.IntegrityError:
        with transaction(repository.path) as connection:
            existing = repository.read_part(connection, sheet_id, part)
            if existing is not None:
                if existing.cut_id != cut_id:
                    raise Problem(409, 'cut_id_mismatch', sheet_id=sheet_id, part=part,
                                  cut_id=cut_id, original_cut_id=existing.cut_id)
                return existing, False
        raise
