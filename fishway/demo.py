"""Run the checked-in, synthetic event files through the normal writer."""
from pathlib import Path
from .input import load
from .store import audit, init, write

FIXTURES = Path(__file__).resolve().parent.parent / 'fixtures'


def events(directory):
    for path in sorted(directory.glob('*.json')):
        with path.open(encoding='utf-8') as stream:
            yield load(stream)


def demo(db):
    init(db)
    results = []
    for mode in ('water', 'fish', 'gate', 'run'):
        for directory in sorted((FIXTURES / mode).iterdir()):
            if directory.is_dir():
                receipts = [write(db, mode, event) for event in events(directory)]
                results.append(dict(scene=directory.name, mode=mode, receipts=receipts,
                                    audit=audit(db, directory.name)))
    return dict(code='DEMO_OK', experiments=results)
