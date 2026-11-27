from dataclasses import dataclass
from enum import StrEnum

from feed.split import split_document
from proof.layout import IssuedLayout


class SheetStatus(StrEnum):
    MOUNTED = 'mounted'
    UNLOADED = 'unloaded'


@dataclass(frozen=True)
class SheetBinding:
    sheet_id: str
    station_id: str
    layout: IssuedLayout
    status: SheetStatus
    split: dict | None = None

    def document(self):
        document = {
            'sheet_id': self.sheet_id,
            'station_id': self.station_id,
            'issue_id': self.layout.issue_id,
            'status': self.status.value,
        }
        if self.split is not None:
            document['split'] = split_document(self.split)
        return document
