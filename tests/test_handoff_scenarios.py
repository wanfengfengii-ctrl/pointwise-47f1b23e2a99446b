"""Verification of whole-vs-cut handoff ordering and lost-answer continuation.

These tests exercise the real JSON HTTP services exactly as CUT_HANDOFF.md
specifies, including the fixture relays and commit-boundary gates.
"""
import http.client
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from finish.http import FinishHandler, FinishService
from press.http import PressHandler, PressService
from tests.cut_handoff_fixture import (
    ExchangeGate, control, listener, print_sample, relay, require, sample_issue,
)
from tests.support import WorkshopTests, evidence
from workshop_http import exchange

SPLIT = {'left': [1, 2], 'right': [3, 4]}


def dead_loopback():
    """A loopback port that is closed, so peer calls fail immediately."""
    import socket
    sock = socket.socket()
    try:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    finally:
        sock.close()
    return f'http://127.0.0.1:{port}'


def tuples(document):
    return [(item['sequence'], item['plate_id'], item['regions'])
            for item in document['impressions']]


class HandoffContractTests(WorkshopTests):
    def issue(self):
        return sample_issue(self.urls['proof'])

    def printed(self, sheet='P1', station='S1', *, split=SPLIT):
        issue_id = self.issue()
        return issue_id, print_sample(self.urls['press'], issue_id, sheet, station, split=split)

    # ---- mount convention -------------------------------------------------

    def test_split_convention_is_fixed_and_normalized(self):
        issue_id = self.issue()
        observed, mount = exchange(self.urls['press'], '/mounts', {
            'station_id': 'S9', 'sheet_id': 'P9', 'issue_id': issue_id,
            'split': {'left': [2, 1, 1], 'right': [4, 3]},
        })
        self.assertEqual(201, observed, mount)
        self.assertEqual({'left': [1, 2], 'right': [3, 4]}, mount['split'])
        sheet = self.request('press', '/sheets/P9', 200)
        self.assertEqual({'left': [1, 2], 'right': [3, 4]}, sheet['split'])

    def test_illegal_split_conventions_rejected(self):
        issue_id = self.issue()
        bad = [
            ('not-an-object', 'x'),
            ('missing-left', {'right': [3, 4]}),
            ('empty-left', {'left': [], 'right': [3, 4]}),
            ('bad-region', {'left': [True], 'right': [3, 4]}),
            ('out-of-domain', {'left': [17], 'right': [2, 3, 4]}),
            ('overlap', {'left': [1, 2], 'right': [2, 3, 4]}),
            ('missing-target-region', {'left': [1], 'right': [3, 4]}),
            ('extra-region', {'left': [1, 2, 5], 'right': [3, 4]}),
        ]
        for index, (label, split) in enumerate(bad):
            with self.subTest(label=label):
                status, doc = exchange(self.urls['press'], '/mounts', {
                    'station_id': f'B-{index}', 'sheet_id': f'Q{index}',
                    'issue_id': issue_id, 'split': split,
                })
                self.assertEqual(400, status, doc)
        # rejected convention never bound a sheet
        self.request('press', '/sheets/P9', 404, error='sheet_not_found')

    # ---- preconditions ----------------------------------------------------

    def test_incomplete_sheet_cannot_hand_off_or_cut(self):
        issue_id = self.issue()
        self.request('press', '/mounts', 201, {
            'station_id': 'S2', 'sheet_id': 'P2', 'issue_id': issue_id, 'split': SPLIT})
        self.request('press', '/impressions', 201, {'sheet_id': 'P2', 'plate_id': 'P'})
        self.request('finish', '/products', 409,
                     {'sheet_id': 'P2', 'request_id': 'w2'}, 'unfinished')
        self.request('press', '/cuts', 409,
                     {'sheet_id': 'P2', 'request_id': 'c2'}, 'unfinished')

    def test_split_sheet_whole_requires_request_id(self):
        self.printed()
        self.request('finish', '/products', 400, {'sheet_id': 'P1'}, 'request_id_required')

    def test_plain_sheet_cannot_be_cut_and_keeps_old_product_shape(self):
        issue_id = self.issue()
        printed = print_sample(self.urls['press'], issue_id, 'P1', 'S1')
        self.request('press', '/cuts', 409,
                     {'sheet_id': 'P1', 'request_id': 'c1'}, 'split_not_selected')
        product = self.request('finish', '/products', 201, {'sheet_id': 'P1'})
        self.assertEqual({'product_id', 'sheet_id', 'issue_id', 'impressions'}, set(product))
        self.assertEqual(printed, product['impressions'])
        self.assertEqual(product, self.request('finish', '/products', 200, {'sheet_id': 'P1'}))

    def test_plain_sheet_request_id_whole_replays(self):
        issue_id = self.issue()
        print_sample(self.urls['press'], issue_id, 'P2', 'S2')
        product = self.request('finish', '/products', 201,
                               {'sheet_id': 'P2', 'request_id': 'plain-w1'})
        self.assertEqual({'product_id', 'sheet_id', 'issue_id', 'impressions'}, set(product))
        again = self.request('finish', '/products', 200,
                             {'sheet_id': 'P2', 'request_id': 'plain-w1'})
        self.assertEqual(product, again)
        self.request('finish', '/products', 409,
                     {'sheet_id': 'P3', 'request_id': 'plain-w1'}, 'request_id_mismatch')

    # ---- ordering 1: cut lands before whole acquires the right ----------

    def test_cut_wins_race_held_snapshot(self):
        self.printed()
        finish_db = self.directory / 'finish.sqlite3'
        gate = ExchangeGate(lambda method, path, body: (method, path) == ('GET', '/sheets/P1'))
        with relay(self.urls['press'], gate) as press_relay, \
                listener(FinishHandler, FinishService(finish_db, press_relay)) as desk, \
                ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(exchange, desk, '/products',
                                  {'sheet_id': 'P1', 'request_id': 'whole-1'})
            snapshot = require(gate.wait(), 200)
            self.assertEqual([1, 2, 3, 4], snapshot['surface']['covered'])
            # no product number while the desk holds the early snapshot
            self.request('finish', '/products/1', 404, error='product_not_found')
            cut = require(exchange(self.urls['press'], '/cuts',
                                   {'sheet_id': 'P1', 'request_id': 'cut-1'}), 201)
            self.assertEqual(1, cut['cut_id'])
            gate.release.set()
            status, rejected = pending.result(timeout=8)
            self.assertEqual(409, status, rejected)
            self.assertEqual('handoff_conflict', rejected['error'])

        right = self.request('finish', '/products', 201,
                            {'sheet_id': 'P1', 'cut_id': cut['cut_id'], 'part': 'right'})
        left = self.request('finish', '/products', 201,
                           {'sheet_id': 'P1', 'cut_id': cut['cut_id'], 'part': 'left'})
        self.assertEqual([(1, 'P', [3]), (2, 'Q', [4])], tuples(right))
        self.assertEqual([(1, 'P', [1]), (3, 'R', [2])], tuples(left))
        self.assertEqual(cut['cut_id'], right['cut_id'])
        self.assertEqual(cut['cut_id'], left['cut_id'])
        self.assertEqual(cut['parts']['right']['part_id'], right['part_id'])
        self.assertEqual(cut['parts']['left']['part_id'], left['part_id'])
        self.assertNotEqual(right['product_id'], left['product_id'])
        # order independent and stable on query/repeat
        self.assertEqual(right, self.request('finish', f"/products/{right['product_id']}", 200))
        self.assertEqual(left, self.request('finish', f"/products/{left['product_id']}", 200))
        self.assertEqual(right, self.request('finish', '/products', 200,
                                             {'sheet_id': 'P1', 'cut_id': 1, 'part': 'right'}))
        self.assertEqual(left, self.request('finish', '/products', 200,
                                            {'sheet_id': 'P1', 'cut_id': 1, 'part': 'left'}))
        # whole stays rejected
        self.request('finish', '/products', 409,
                     {'sheet_id': 'P1', 'request_id': 'whole-2'}, 'handoff_conflict')
        evidence('cut-handoff-right-first',
                 {'pressed': ['P[1,3]', 'Q[4]', 'R[2]'], 'split': SPLIT, 'order': 'cut before whole claim'},
                 {'right': [(1, 'P', [3]), (2, 'Q', [4])],
                  'left': [(1, 'P', [1]), (3, 'R', [2])], 'whole': 409},
                 {'right': tuples(right), 'left': tuples(left), 'whole': rejected['error']},
                 'same cut_id, distinct queryable product ids',
                 {'cut_id': right['cut_id'], 'distinct_products': right['product_id'] != left['product_id']},
                 ['press/handoffs.py', 'press/cuts.py', 'finish/handoff.py', 'finish/repository.py'],
                 'The held whole snapshot loses to the atomically committed cut; each half keeps only its regions and original sequence.')

    # ---- ordering 2: whole right first blocks the knife ------------------

    def test_whole_claim_without_product_blocks_cut(self):
        self.printed('P2', 'S2')
        # Persistent whole handoff right exists, but no product number yet.
        claim = self.request('press', '/handoffs/claim', 201,
                             {'sheet_id': 'P2', 'kind': 'whole', 'request_id': 'w-1'})
        self.assertEqual('whole', claim['kind'])
        self.request('finish', '/products/1', 404, error='product_not_found')
        self.request('press', '/cuts', 409,
                     {'sheet_id': 'P2', 'request_id': 'c-1'}, 'handoff_conflict')
        self.request('press', '/cuts/1', 404, error='cut_not_found')
        # continuing the original whole request issues exactly one number
        product = self.request('finish', '/products', 201,
                               {'sheet_id': 'P2', 'request_id': 'w-1'})
        self.assertEqual(1, product['product_id'])
        again = self.request('finish', '/products', 200,
                             {'sheet_id': 'P2', 'request_id': 'w-1'})
        self.assertEqual(product, again)
        self.request('finish', '/products/2', 404, error='product_not_found')
        # same request number with changed parameters is rejected
        self.request('finish', '/products', 409,
                     {'sheet_id': 'P9', 'request_id': 'w-1'}, 'request_id_mismatch')
        evidence('whole-handoff-blocks-cut',
                 {'sheet': 'P2', 'request_id': 'w-1', 'state': 'whole claim committed, no product yet'},
                 {'cut': 409, 'cut_first_execution': 404, 'whole_products': 1},
                 {'cut': 'handoff_conflict', 'cut_lookup': 'cut_not_found',
                  'product_id': product['product_id']},
                 'same request re-run returns the single fixed whole product',
                 {'repeat_status': 200, 'product_id': again['product_id']},
                 ['press/handoffs.py', 'press/cuts.py', 'finish/handoff.py'],
                 'A persistent whole decision forbids the knife even before the product number exists.')

    def test_whole_public_call_first_blocks_cut(self):
        self.printed()
        product = self.request('finish', '/products', 201,
                               {'sheet_id': 'P1', 'request_id': 'whole-1'})
        cut_status, cut_doc = exchange(self.urls['press'], '/cuts',
                                       {'sheet_id': 'P1', 'request_id': 'cut-1'})
        self.assertEqual(409, cut_status, cut_doc)
        self.request('press', '/cuts/1', 404, error='cut_not_found')
        repeat = self.request('finish', '/products', 200,
                              {'sheet_id': 'P1', 'request_id': 'whole-1'})
        self.assertEqual(product, repeat)

    # ---- ordering 3: split right pending, then cut, then parts ----------

    def test_parts_wait_for_actual_cut(self):
        self.printed()
        # The documented part request chooses split delivery and acquires the
        # persistent split right; without a landed cut it is pending (202).
        for part in ('right', 'left'):
            status, doc = exchange(self.urls['finish'], '/products',
                                   {'sheet_id': 'P1', 'cut_id': 1, 'part': part})
            self.assertEqual(202, status, doc)
            self.assertEqual('cut_pending', doc['error'])
        # the split decision is now persistent and blocks whole issuance
        self.request('press', '/handoffs/P1', 200)
        self.request('finish', '/products', 409,
                     {'sheet_id': 'P1', 'request_id': 'w-late'}, 'handoff_conflict')
        self.request('finish', '/products/1', 404, error='product_not_found')
        self.request('finish', '/products/2', 404, error='product_not_found')
        cut = self.request('press', '/cuts', 201,
                           {'sheet_id': 'P1', 'request_id': 'cut-1'})
        self.assertEqual(1, cut['cut_id'])
        right = self.request('finish', '/products', 201,
                             {'sheet_id': 'P1', 'cut_id': 1, 'part': 'right'})
        left = self.request('finish', '/products', 201,
                            {'sheet_id': 'P1', 'cut_id': 1, 'part': 'left'})
        self.assertEqual([(1, 'P', [3]), (2, 'Q', [4])], tuples(right))
        self.assertEqual([(1, 'P', [1]), (3, 'R', [2])], tuples(left))

    def test_cold_part_request_pends_without_cut(self):
        self.printed('P2', 'S2')
        status, doc = exchange(self.urls['finish'], '/products',
                               {'sheet_id': 'P2', 'cut_id': 1, 'part': 'left'})
        self.assertEqual(202, status, doc)
        # the cut resource itself is still absent until actually executed
        self.request('press', '/cuts/1', 404, error='cut_not_found')
        self.request('finish', '/products/1', 404, error='product_not_found')

    def test_known_cut_from_other_sheet_conflicts(self):
        issue_id = self.issue()
        print_sample(self.urls['press'], issue_id, 'P1', 'S1', split=SPLIT)
        print_sample(self.urls['press'], issue_id, 'P2', 'S2', split=SPLIT)
        cut1 = require(exchange(self.urls['press'], '/cuts',
                                {'sheet_id': 'P1', 'request_id': 'c1'}), 201)
        status, doc = exchange(self.urls['finish'], '/products',
                                {'sheet_id': 'P2', 'cut_id': cut1['cut_id'], 'part': 'left'})
        self.assertEqual(409, status, doc)
        self.assertEqual('cut_sheet_mismatch', doc['error'])

    # ---- unload preserves the first execution ----------------------------

    def test_unload_after_cut_preserves_it_and_parts(self):
        self.printed()
        cut = self.request('press', '/cuts', 201,
                           {'sheet_id': 'P1', 'request_id': 'c1'})
        self.request('press', '/unloads', 200, {'station_id': 'S1', 'sheet_id': 'P1'})
        self.assertEqual('unloaded', self.request('press', '/sheets/P1', 200)['status'])
        self.assertEqual(cut, self.request('press', '/cuts/1', 200))
        right = self.request('finish', '/products', 201,
                             {'sheet_id': 'P1', 'cut_id': 1, 'part': 'right'})
        left = self.request('finish', '/products', 201,
                            {'sheet_id': 'P1', 'cut_id': 1, 'part': 'left'})
        self.assertEqual([(1, 'P', [3]), (2, 'Q', [4])], tuples(right))
        self.assertEqual([(1, 'P', [1]), (3, 'R', [2])], tuples(left))

    # ---- lost answers and reopen with the peer stopped -------------------

    def test_lost_cut_reply_reopen_press_without_peer(self):
        self.printed()
        gate = ExchangeGate(lambda m, p, b: (m, p) == ('POST', '/cuts'), drop_reply=True)
        gate.release.set()
        with relay(self.urls['press'], gate) as press_desk:
            with self.assertRaises(http.client.RemoteDisconnected):
                exchange(press_desk, '/cuts', {'sheet_id': 'P1', 'request_id': 'cut-1'})
            saved = require(gate.wait(), 201)
        self.assertEqual(1, saved['cut_id'])
        # same request continues against the original endpoint
        self.assertEqual(saved, require(exchange(self.urls['press'], '/cuts',
                                                {'sheet_id': 'P1', 'request_id': 'cut-1'}), 200))
        # reopen the number-issuing endpoint with its upstream peer down
        self.stop()
        dead_proof = dead_loopback()
        with listener(PressHandler, PressService(self.directory / 'press.sqlite3', dead_proof)) as reopened:
            again = require(exchange(reopened, '/cuts',
                                     {'sheet_id': 'P1', 'request_id': 'cut-1'}), 200)
            self.assertEqual(saved, again)
            mismatch, doc = exchange(reopened, '/cuts',
                                     {'sheet_id': 'P2', 'request_id': 'cut-1'})
            self.assertEqual(409, mismatch, doc)
            self.assertEqual(saved, require(exchange(reopened, '/cuts/1'), 200))

    def test_lost_part_issue_reopen_finish_with_press_down(self):
        self.printed()
        saved_cut = self.request('press', '/cuts', 201,
                                 {'sheet_id': 'P1', 'request_id': 'cut-1'})
        gate = ExchangeGate(
            lambda m, p, b: (m, p) == ('POST', '/products') and b.get('part') == 'right',
            drop_reply=True)
        gate.release.set()
        with relay(self.urls['finish'], gate) as desk:
            with self.assertRaises(http.client.RemoteDisconnected):
                exchange(desk, '/products',
                         {'sheet_id': 'P1', 'cut_id': 1, 'part': 'right'})
            saved_product = require(gate.wait(), 201)
        # same-param continuation re-collects the fixed product
        self.assertEqual(saved_product, self.request(
            'finish', '/products', 200, {'sheet_id': 'P1', 'cut_id': 1, 'part': 'right'}))
        # reopen the desk with the press stopped
        self.stop()
        dead_press = dead_loopback()
        with listener(FinishHandler, FinishService(self.directory / 'finish.sqlite3', dead_press)) as desk:
            replayed = require(exchange(desk, '/products',
                                        {'sheet_id': 'P1', 'cut_id': 1, 'part': 'right'}), 200)
            self.assertEqual(saved_product, replayed)
            fetched = require(exchange(desk, f"/products/{saved_product['product_id']}"), 200)
            self.assertEqual(saved_product, fetched)
            # same part, changed cut parameter -> 409, locally, no new number
            status, doc = exchange(desk, '/products',
                                   {'sheet_id': 'P1', 'cut_id': 2, 'part': 'right'})
            self.assertEqual(409, status, doc)
            # the unissued left half cannot be verified while the peer is down -> 202
            status, doc = exchange(desk, '/products',
                                   {'sheet_id': 'P1', 'cut_id': 1, 'part': 'left'})
            self.assertEqual(202, status, doc)
        evidence('lost-answer-recollect',
                 {'lost': 'part issuance reply after commit', 'reopen': 'finish only', 'peer': 'stopped'},
                 {'same_params': 200, 'get': 200, 'changed_cut': 409, 'unissued_peer_down': 202},
                 {'same_params': replayed['product_id'], 'fetched': fetched['product_id'],
                  'changed_cut': 'cut_id_mismatch', 'pending': status},
                 'fixed product document unchanged',
                 {'equals_saved': replayed == saved_product and fetched == saved_product},
                 ['finish/repository.py', 'finish/handoff.py', 'finish/http.py'],
                 'A saved issuance is re-collected from the issuing desk database with the press offline.')

    def test_whole_unverified_then_continuation_and_offline_recollect(self):
        self.printed()
        finish_db = self.directory / 'finish.sqlite3'
        dead_press = dead_loopback()
        with listener(FinishHandler, FinishService(finish_db, dead_press)) as desk:
            status, doc = exchange(desk, '/products',
                                   {'sheet_id': 'P1', 'request_id': 'whole-1'})
            self.assertEqual(202, status, doc)
            self.assertEqual(404, exchange(desk, '/products/1')[0])
        # press reachable again: continue with the original request number
        with listener(FinishHandler, FinishService(finish_db, self.urls['press'])) as desk:
            product = require(exchange(desk, '/products',
                                       {'sheet_id': 'P1', 'request_id': 'whole-1'}), 201)
            again = require(exchange(desk, '/products',
                                     {'sheet_id': 'P1', 'request_id': 'whole-1'}), 200)
            self.assertEqual(product, again)
        # after completion, reopen with the peer stopped: local re-collection
        with listener(FinishHandler, FinishService(finish_db, dead_press)) as desk:
            offline = require(exchange(desk, '/products',
                                       {'sheet_id': 'P1', 'request_id': 'whole-1'}), 200)
            self.assertEqual(product, offline)
            self.assertEqual(product, require(exchange(desk, f"/products/{product['product_id']}"), 200))

    def test_left_can_be_issued_first_and_reopen_keeps_all(self):
        self.printed()
        cut = self.request('press', '/cuts', 201,
                           {'sheet_id': 'P1', 'request_id': 'c1'})
        left = self.request('finish', '/products', 201,
                            {'sheet_id': 'P1', 'cut_id': cut['cut_id'], 'part': 'left'})
        right = self.request('finish', '/products', 201,
                             {'sheet_id': 'P1', 'cut_id': cut['cut_id'], 'part': 'right'})
        self.assertEqual([(1, 'P', [1]), (3, 'R', [2])], tuples(left))
        self.assertEqual([(1, 'P', [3]), (2, 'Q', [4])], tuples(right))
        self.reopen()
        self.assertEqual(left, self.request('finish', f"/products/{left['product_id']}", 200))
        self.assertEqual(right, self.request('finish', f"/products/{right['product_id']}", 200))
        self.assertEqual(left, self.request('finish', '/products', 200,
                                            {'sheet_id': 'P1', 'cut_id': 1, 'part': 'left'}))
        self.assertEqual(cut, self.request('press', '/cuts/1', 200))

    # ---- true parallel exclusivity --------------------------------------

    def test_parallel_whole_and_cut_have_one_winner(self):
        for round_index in range(3):
            sheet = f'R{round_index}'
            station = f'T{round_index}'
            self.printed(sheet, station=station)
            with ThreadPoolExecutor(max_workers=2) as pool:
                whole_future = pool.submit(
                    exchange, self.urls['finish'], '/products',
                    {'sheet_id': sheet, 'request_id': f'w-{round_index}'})
                cut_future = pool.submit(
                    exchange, self.urls['press'], '/cuts',
                    {'sheet_id': sheet, 'request_id': f'c-{round_index}'})
                whole_status, whole_doc = whole_future.result(timeout=10)
                cut_status, cut_doc = cut_future.result(timeout=10)
            self.assertIn((whole_status, cut_status), {(201, 409), (409, 201)},
                          f'round {round_index}: whole={whole_status} {whole_doc}, cut={cut_status} {cut_doc}')
            if cut_status == 201:
                self.assertEqual('handoff_conflict', whole_doc['error'])
                right = self.request('finish', '/products', 201,
                                     {'sheet_id': sheet, 'cut_id': cut_doc['cut_id'], 'part': 'right'})
                self.assertTrue(right['impressions'])
            else:
                self.assertEqual(409, cut_status)
                self.assertEqual('handoff_conflict', cut_doc['error'])
                product = self.request('finish', '/products', 200,
                                       {'sheet_id': sheet, 'request_id': f'w-{round_index}'})
                self.assertEqual(sheet, product['sheet_id'])


class FixtureControlTests(unittest.TestCase):
    def test_plain_paper_gate_and_drop_control(self):
        with tempfile.TemporaryDirectory(prefix='handoff-control-') as temporary:
            result = control(Path(temporary))
        order = [item['plate_id'] for item in result['released_product']['impressions']]
        self.assertEqual(['P', 'Q', 'R'], order)
        self.assertEqual(1, result['released_product']['product_id'])
        self.assertEqual(2, result['recovered_product']['product_id'])
        self.assertEqual(order, [item['plate_id']
                                 for item in result['recovered_product']['impressions']])


if __name__ == '__main__':
    unittest.main()
