"""Fixed left/right plate-region convention chosen when paper is mounted."""
from catalog.regions import RegionDomain, normalize_regions
from workshop_http import Problem

LEFT = 'left'
RIGHT = 'right'
PARTS = (LEFT, RIGHT)


def parse_split(value, target, domain: RegionDomain | None = None):
    """Normalize and validate a mount-time split convention.

    Both halves follow the original region rules.  They must be non-empty,
    mutually exclusive and together cover exactly the issued target regions.
    Returns ``{'left': (..), 'right': (..)}`` or ``None`` for ordinary paper.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise Problem(400, 'invalid_split', reason='split_must_be_object')
    domain = domain or RegionDomain()
    left = normalize_regions(value.get(LEFT), domain, field='split.left')
    right = normalize_regions(value.get(RIGHT), domain, field='split.right')
    left_set, right_set = set(left), set(right)
    overlap = sorted(left_set & right_set)
    if overlap:
        raise Problem(400, 'split_overlap', overlap=overlap,
                     left=list(left), right=list(right))
    target_set = set(target)
    chosen = left_set | right_set
    missing = sorted(target_set - chosen)
    extra = sorted(chosen - target_set)
    if missing or extra:
        raise Problem(400, 'invalid_split', missing=missing, extra=extra,
                      target=sorted(target_set), left=list(left), right=list(right))
    return {LEFT: left, RIGHT: right}


def split_document(split):
    if split is None:
        return None
    return {LEFT: list(split[LEFT]), RIGHT: list(split[RIGHT])}
