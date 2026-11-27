from finish.handoff import issue_part, issue_whole
from finish.issue import finish_sheet
from finish.lookup import get_product
from finish.repository import ProductRepository
from workshop_http import Problem, WorkshopHandler, identifier, positive_id, read_peer, run_server, service_arguments


class FinishService:
    def __init__(self, database, press_url=None):
        self.press_url = press_url
        self.products = ProductRepository(database)
        self.products.initialize()

    def finish(self, sheet_id):
        snapshot = read_peer(self.press_url, f'/sheets/{sheet_id}')
        return finish_sheet(self.products, sheet_id, snapshot)

    def finish_whole(self, sheet_id, request_id=None):
        return issue_whole(self.products, self.press_url, sheet_id, request_id)

    def issue_part(self, sheet_id, cut_id, part):
        return issue_part(self.products, self.press_url, sheet_id, cut_id, part)


class FinishHandler(WorkshopHandler):
    def route(self, method, parts, query, data):
        service = self.server.application
        match method, parts:
            case 'POST', ['products'] if 'part' in data or 'cut_id' in data:
                sheet = identifier(data.get('sheet_id'), 'sheet_id')
                cut_id = positive_id(data.get('cut_id'), 'cut_id')
                part = data.get('part')
                if part not in ('left', 'right'):
                    raise Problem(400, 'invalid_part', part=part)
                product, created = service.issue_part(sheet, cut_id, part)
                return (201 if created else 200), product.document()
            case 'POST', ['products']:
                sheet = identifier(data.get('sheet_id'), 'sheet_id')
                request_id = data.get('request_id')
                request_id = identifier(request_id, 'request_id') if request_id is not None else None
                product, created = service.finish_whole(sheet, request_id)
                return (201 if created else 200), product.document()
            case 'GET', ['products', raw_id]:
                product_id = positive_id(raw_id, 'product_id')
                return 200, get_product(service.products, product_id).document()
            case _:
                raise Problem(404, 'route_not_found')


def main(argv=None):
    args = service_arguments('Woodblock finish service', 'press', argv)
    run_server(FinishHandler, FinishService(args.db, args.upstream), args.port)


if __name__ == '__main__':
    main()
