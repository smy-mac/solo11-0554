"""JSON command line for the offline laboratory."""
import argparse
import json
import sqlite3
import sys
from . import store
from .demo import demo
from .input import Invalid, load


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Invalid('ARGUMENT_ERROR', message)


REHEARSE_VERBS = ('rehearse', 'rehearsal', 'plan', 'trial')


def main(argv=None):
    parser = Parser(prog='python -B -m fishway')
    verbs = parser.add_subparsers(dest='verb', required=True)
    for verb in ('init', 'water', 'fish', 'gate', 'run', 'show', 'audit', 'demo',
                 *REHEARSE_VERBS):
        command = verbs.add_parser(verb)
        command.add_argument('--db', required=True)
        if verb in ('water', 'fish', 'gate', 'run'):
            command.add_argument('--input', required=True)
        if verb in ('show', 'audit', *REHEARSE_VERBS):
            command.add_argument('--scene', required=True)
        if verb == 'show':
            command.add_argument('--version', type=int)
        if verb in REHEARSE_VERBS:
            command.add_argument('--version', type=int)
            command.add_argument('--input', required=True)
    status = 0
    try:
        args = parser.parse_args(argv)
        if args.verb == 'init':
            output = store.init(args.db)
        elif args.verb == 'demo':
            output = demo(args.db)
        elif args.verb == 'show':
            output = store.show(args.db, args.scene, args.version)
        elif args.verb == 'audit':
            output = store.audit(args.db, args.scene)
        elif args.verb in REHEARSE_VERBS:
            try:
                with open(args.input, encoding='utf-8') as stream:
                    sheet = load(stream)
            except (OSError, UnicodeError, ValueError, RecursionError) as exc:
                if isinstance(exc, Invalid):
                    raise
                raise Invalid('INPUT_FILE_ERROR', str(exc)) from exc
            output = store.rehearse(args.db, args.scene, args.version, sheet)
        else:
            try:
                with open(args.input, encoding='utf-8') as stream:
                    event = load(stream)
            except (OSError, UnicodeError, ValueError, RecursionError) as exc:
                if isinstance(exc, Invalid):
                    raise
                raise Invalid('INPUT_FILE_ERROR', str(exc)) from exc
            output = store.write(args.db, args.verb, event)
    except Invalid as exc:
        status, output = 2, dict(code=exc.code, field=exc.field)
    except store.Difference as exc:
        status, output = 3, dict(code='AUDIT_DIFFERENCE', **exc.detail)
    except (sqlite3.Error, OSError, RuntimeError, KeyError, ValueError, TypeError) as exc:
        status, output = 3, dict(code='STORAGE_ERROR', detail=str(exc))
    print(json.dumps(output, ensure_ascii=False, sort_keys=True))
    return status


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    raise SystemExit(main())
