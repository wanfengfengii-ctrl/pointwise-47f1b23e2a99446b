import json
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path

from finish.http import FinishHandler, FinishService
from press.http import PressHandler, PressService
from proof.http import ProofHandler, ProofService
from workshop_http import WorkshopServer, exchange


@contextmanager
def open_workshop(directory):
    proof = ProofService(directory / 'proof.sqlite3')
    press = PressService(directory / 'press.sqlite3')
    finish = FinishService(directory / 'finish.sqlite3')
    with ExitStack() as stack:
        servers = {
            'proof': stack.enter_context(WorkshopServer(ProofHandler, proof)),
            'press': stack.enter_context(WorkshopServer(PressHandler, press)),
            'finish': stack.enter_context(WorkshopServer(FinishHandler, finish)),
        }
        urls = {name: server.url for name, server in servers.items()}
        proof.press_url = urls['press']
        press.proof_url = urls['proof']
        finish.press_url = urls['press']
        for name, server in servers.items():
            worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, name=f'{name}-http')
            worker.start()
            stack.callback(stop_listener, server, worker)
        yield urls


def stop_listener(server, worker):
    server.shutdown()
    worker.join()


def read_sample():
    source = Path(__file__).with_name('samples') / 'workday.json'
    return json.loads(source.read_text(encoding='utf-8'))


def sample_revision(sample, name, artwork='river'):
    return {'artwork_id': artwork, 'target': sample['target'], 'plates': sample[name]}


def _request(urls, service, path, status, body=None, error=None):
    observed, result = exchange(urls[service], path, body)
    if observed != status or (error is not None and result.get('error') != error):
        raise RuntimeError(f'{service} {path}: expected {status} {error or ""}, got {observed} {result}')
    return result


def _expect(label, observed, expected):
    if observed != expected:
        raise RuntimeError(f'{label}: expected {expected!r}, got {observed!r}')


def classic_demo():
    sample = read_sample()
    with tempfile.TemporaryDirectory(prefix='woodblock-') as temporary:
        directory = Path(temporary)
        with open_workshop(directory) as urls:
            revision = _request(urls, 'proof', '/revisions', 201, sample_revision(sample, 'main'))
            layout = _request(urls, 'proof', '/layouts', 201, {'revision_id': revision['revision_id']})
            issue_id = layout['issue_id']
            _expect('proof witness', layout['witness'], ['A', 'B'])
            blocked = _request(urls, 'proof', '/revisions', 201, sample_revision(sample, 'unissuable', 'study'))
            no_proof = _request(urls, 'proof', '/layouts', 422, {'revision_id': blocked['revision_id']}, 'no_exact_cover')
            mount = {'station_id': 'bench-1', 'sheet_id': 'trial', 'issue_id': issue_id}
            _request(urls, 'press', '/mounts', 201, mount)
            advice_path = f'/layouts/{issue_id}/advice?sheet_id=trial'
            advice = _request(urls, 'proof', advice_path, 200)
            _expect('blank choices', advice['next_plates'], ['A', 'B', 'C', 'D'])
            late_a = {'sheet_id': 'trial', 'plate_id': advice['next_plates'][0]}
            old_d = {'sheet_id': 'trial', 'plate_id': advice['next_plates'][-1]}
            dead_end = _request(urls, 'press', '/impressions', 422, {'sheet_id': 'trial', 'plate_id': 'E'}, 'no_continuation')
            blank = _request(urls, 'press', '/sheets/trial', 200)
            _expect('blank after rejected E', blank['impressions'], [])
            first = _request(urls, 'press', '/impressions', 201, {'sheet_id': 'trial', 'plate_id': 'C'})
            overlap = _request(urls, 'press', '/impressions', 409, late_a, 'region_conflict')
            partial = _request(urls, 'press', '/sheets/trial', 200)
            _expect('partial surface', partial['surface']['covered'], [1, 3])
            _expect('partial impressions', partial['impressions'], [first])
            unfinished = _request(urls, 'finish', '/products', 409, {'sheet_id': 'trial'}, 'unfinished')
            revised = _request(urls, 'proof', '/revisions', 201, sample_revision(sample, 'revised'))
            new_layout = _request(urls, 'proof', '/layouts', 201, {'revision_id': revised['revision_id']})
            _expect('revised witness', new_layout['witness'], ['F', 'G'])
            second = _request(urls, 'press', '/impressions', 201, old_d)
            _expect('completion regions', second['regions'], [2, 4])
            _expect('second imprint issue', second['issue_id'], issue_id)
            complete_advice = _request(urls, 'proof', advice_path, 200)
            _expect('completed choices', complete_advice['next_plates'], [])
            product = _request(urls, 'finish', '/products', 201, {'sheet_id': 'trial'})
            _expect('actual sequence', [item['plate_id'] for item in product['impressions']], ['C', 'D'])
            _expect('product provenance', (product['issue_id'], product['impressions']), (issue_id, [first, second]))
            _request(urls, 'press', '/unloads', 200, {'station_id': 'bench-1', 'sheet_id': 'trial'})
        with open_workshop(directory) as urls:
            collected = _request(urls, 'finish', f"/products/{product['product_id']}", 200)
            _expect('archived product after reopening', collected, product)
        print(json.dumps({
            'witness': layout['witness'], 'blank_advice': advice['next_plates'],
            'rejected': [no_proof, dead_end, overlap, unfinished],
            'partial_surface': partial['surface'], 'new_issue_id': new_layout['issue_id'],
            'collected': collected,
        }, ensure_ascii=False, sort_keys=True))


def _cut_demo_request(urls, service, path, body=None, status=201):
    observed, result = exchange(urls[service], path, body)
    _expect(f'cut demo {service} {path} status', observed, status)
    return result


def cut_handoff_demo():
    """Deliver the left and right halves separately over real HTTP."""
    split = {'left': [1, 2], 'right': [3, 4]}
    with tempfile.TemporaryDirectory(prefix='woodblock-cut-demo-') as temporary:
        directory = Path(temporary)
        with open_workshop(directory) as urls:
            revision = _cut_demo_request(urls, 'proof', '/revisions', {
                'artwork_id': 'three-plate',
                'target': [1, 2, 3, 4],
                'plates': [
                    {'plate_id': 'P', 'regions': [1, 3]},
                    {'plate_id': 'Q', 'regions': [4]},
                    {'plate_id': 'R', 'regions': [2]},
                ],
            })
            issue = _cut_demo_request(urls, 'proof', '/layouts',
                                      {'revision_id': revision['revision_id']})
            issue_id = issue['issue_id']
            mount = _cut_demo_request(urls, 'press', '/mounts', {
                'station_id': 'CUT-1', 'sheet_id': 'P1',
                'issue_id': issue_id, 'split': split,
            })
            receipts = [
                _cut_demo_request(urls, 'press', '/impressions',
                                  {'sheet_id': 'P1', 'plate_id': plate})
                for plate in ('P', 'Q', 'R')
            ]
            cut = _cut_demo_request(urls, 'press', '/cuts',
                                    {'sheet_id': 'P1', 'request_id': 'demo-cut-1'})
            right = _cut_demo_request(urls, 'finish', '/products', {
                'sheet_id': 'P1', 'cut_id': cut['cut_id'], 'part': 'right'})
            left = _cut_demo_request(urls, 'finish', '/products', {
                'sheet_id': 'P1', 'cut_id': cut['cut_id'], 'part': 'left'})
            right_again = _cut_demo_request(
                urls, 'finish', '/products',
                {'sheet_id': 'P1', 'cut_id': cut['cut_id'], 'part': 'right'}, status=200)
            right_fetched = _cut_demo_request(
                urls, 'finish', f"/products/{right['product_id']}", status=200)
            left_fetched = _cut_demo_request(
                urls, 'finish', f"/products/{left['product_id']}", status=200)

            right_rows = [(item['sequence'], item['plate_id'], item['regions'])
                          for item in right['impressions']]
            left_rows = [(item['sequence'], item['plate_id'], item['regions'])
                         for item in left['impressions']]
            _expect('right half impressions', right_rows, [(1, 'P', [3]), (2, 'Q', [4])])
            _expect('left half impressions', left_rows, [(1, 'P', [1]), (3, 'R', [2])])
            _expect('right re-collect', right_again, right)
            _expect('right query document', right_fetched, right)
            _expect('left query document', left_fetched, left)
            _expect('shared cut id', left['cut_id'], right['cut_id'])
            if left['product_id'] == right['product_id']:
                raise RuntimeError('the two halves must receive distinct product ids')

            # Whole retention loses to the already-landed cut.
            whole_status, whole_conflict = exchange(
                urls['finish'], '/products',
                {'sheet_id': 'P1', 'request_id': 'demo-whole-late'})
            _expect('late whole rejected', whole_status, 409)

        # Reopen the desk alone against a stopped press: fixed products are local.
        finish_server = WorkshopServer(
            FinishHandler, FinishService(directory / 'finish.sqlite3', 'http://127.0.0.1:9'))
        worker = threading.Thread(target=finish_server.serve_forever,
                                  kwargs={'poll_interval': 0.05}, daemon=True)
        worker.start()
        try:
            offline_right = _cut_demo_request(
                {'finish': finish_server.url}, 'finish', '/products',
                {'sheet_id': 'P1', 'cut_id': cut['cut_id'], 'part': 'right'}, status=200)
            offline_left = _cut_demo_request(
                {'finish': finish_server.url}, 'finish',
                f"/products/{left['product_id']}", status=200)
        finally:
            finish_server.shutdown()
            worker.join()
        _expect('offline right re-collect', offline_right, right)
        _expect('offline left fetch', offline_left, left)

    summary = {
        'mount_split': mount['split'],
        'actual_impressions': receipts,
        'cut': cut,
        'right_product': right,
        'left_product': left,
        'right_provenance_rows': right_rows,
        'left_provenance_rows': left_rows,
        'late_whole_conflict': whole_conflict,
        'offline_recollect': {'right': offline_right['product_id'],
                             'left': offline_left['product_id']},
    }
    print('CUT_HANDOFF_DEMO ' + json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return summary


def main():
    classic_demo()
    cut_handoff_demo()


if __name__ == '__main__':
    main()
