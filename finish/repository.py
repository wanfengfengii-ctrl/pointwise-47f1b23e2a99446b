import json
from dataclasses import dataclass

from press.impressions import Impression
from workshop_db import initialize_schema, pack_json


SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS products (
        product_id INTEGER PRIMARY KEY,
        sheet_id TEXT NOT NULL,
        issue_id INTEGER NOT NULL,
        kind TEXT NOT NULL DEFAULT 'whole' CHECK (kind IN ('whole', 'part')),
        request_id TEXT,
        cut_id INTEGER,
        part TEXT CHECK (part IS NULL OR part IN ('left', 'right')),
        part_id TEXT
    )''',
    '''CREATE TABLE IF NOT EXISTS product_impressions (
        product_id INTEGER NOT NULL REFERENCES products(product_id),
        sequence INTEGER NOT NULL CHECK (sequence > 0),
        plate_id TEXT NOT NULL,
        regions TEXT NOT NULL,
        PRIMARY KEY (product_id, sequence)
    )''',
    '''CREATE UNIQUE INDEX IF NOT EXISTS products_whole_sheet_idx
       ON products(sheet_id) WHERE kind = 'whole' ''',
    '''CREATE UNIQUE INDEX IF NOT EXISTS products_part_idx
       ON products(sheet_id, part) WHERE kind = 'part' ''',
    '''CREATE UNIQUE INDEX IF NOT EXISTS products_request_idx
       ON products(request_id) WHERE request_id IS NOT NULL''',
)

# Additive columns used when opening a database created by the original flow.
EXTRA_COLUMNS = (
    ("kind", "TEXT NOT NULL DEFAULT 'whole'"),
    ('request_id', 'TEXT'),
    ('cut_id', 'INTEGER'),
    ('part', 'TEXT'),
    ('part_id', 'TEXT'),
)


@dataclass(frozen=True)
class Product:
    product_id: int
    sheet_id: str
    issue_id: int
    impressions: tuple[Impression, ...]
    request_id: str | None = None
    cut_id: int | None = None
    part: str | None = None
    part_id: str | None = None

    def document(self):
        document = {
            'product_id': self.product_id,
            'sheet_id': self.sheet_id,
            'issue_id': self.issue_id,
            'impressions': [impression.document() for impression in self.impressions],
        }
        if self.part is not None:
            document['cut_id'] = self.cut_id
            document['part'] = self.part
            document['part_id'] = self.part_id
        return document


class ProductRepository:
    def __init__(self, path):
        self.path = path

    def initialize(self):
        initialize_schema(self.path, (SCHEMA[0], SCHEMA[1]))
        self._ensure_columns()
        initialize_schema(self.path, SCHEMA[2:])

    def _ensure_columns(self):
        import sqlite3
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            columns = {row[1] for row in connection.execute('PRAGMA table_info(products)')}
            for name, declaration in EXTRA_COLUMNS:
                if name not in columns:
                    connection.execute(f'ALTER TABLE products ADD COLUMN {name} {declaration}')
            connection.commit()
        finally:
            connection.close()

    def archive(self, connection, sheet_id, issue_id, facts, *,
                kind='whole', request_id=None, cut_id=None, part=None, part_id=None):
        result = connection.execute(
            '''INSERT INTO products
               (sheet_id, issue_id, kind, request_id, cut_id, part, part_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)''',
            (sheet_id, issue_id, kind, request_id, cut_id, part, part_id),
        )
        product_id = result.lastrowid
        connection.executemany(
            '''INSERT INTO product_impressions (product_id, sequence, plate_id, regions)
               VALUES (?, ?, ?, ?)''',
            [(product_id, fact.sequence, fact.plate_id, pack_json(fact.regions)) for fact in facts],
        )
        return Product(product_id, sheet_id, issue_id, tuple(facts),
                       request_id, cut_id, part, part_id)

    def read_product(self, connection, product_id):
        row = connection.execute('SELECT * FROM products WHERE product_id = ?', (product_id,)).fetchone()
        return self._product(connection, row)

    def read_for_sheet(self, connection, sheet_id):
        """The whole-sheet product for a sheet (original flow)."""
        row = connection.execute(
            "SELECT * FROM products WHERE sheet_id = ? AND kind = 'whole'", (sheet_id,),
        ).fetchone()
        return self._product(connection, row)

    def read_any_for_sheet(self, connection, sheet_id):
        row = connection.execute(
            'SELECT * FROM products WHERE sheet_id = ? ORDER BY product_id LIMIT 1', (sheet_id,),
        ).fetchone()
        return self._product(connection, row)

    def read_part(self, connection, sheet_id, part):
        row = connection.execute(
            "SELECT * FROM products WHERE sheet_id = ? AND kind = 'part' AND part = ?",
            (sheet_id, part),
        ).fetchone()
        return self._product(connection, row)

    def read_by_request(self, connection, request_id):
        row = connection.execute(
            'SELECT * FROM products WHERE request_id = ?', (request_id,),
        ).fetchone()
        return self._product(connection, row)

    @staticmethod
    def _product(connection, row):
        if row is None:
            return None
        rows = connection.execute(
            '''SELECT sequence, plate_id, regions FROM product_impressions
               WHERE product_id = ? ORDER BY sequence''',
            (row['product_id'],),
        )
        facts = tuple(
            Impression(row['sheet_id'], row['issue_id'], detail['plate_id'], detail['sequence'],
                       tuple(json.loads(detail['regions'])))
            for detail in rows
        )
        keys = row.keys()
        return Product(
            row['product_id'], row['sheet_id'], row['issue_id'], facts,
            row['request_id'] if 'request_id' in keys else None,
            row['cut_id'] if 'cut_id' in keys else None,
            row['part'] if 'part' in keys else None,
            row['part_id'] if 'part_id' in keys else None,
        )
