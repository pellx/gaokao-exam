"""Convert whole-paper v1 paper.json files into the v2 directory layout.

  python -I -X utf8 pipeline/convert_v1_to_v2.py parsed/数学/2026/一模/x.pdf/paper.json
  python -I -X utf8 pipeline/convert_v1_to_v2.py --all parsed/ --check     # verify only, write nothing
  python -I -X utf8 pipeline/convert_v1_to_v2.py --all parsed/ --dry-run   # report what would change

A paper is written only after its split has been joined back and compared equal
to the original; after writing, it is read back from disk and compared again.
An already-converted directory is verified and left untouched. assets/ is never
read or written. Standard library only.
"""
import argparse
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location('gaokao_paper_io', HERE / 'paper_io.py')
paper_io = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(paper_io)


def moved_flags(data):
    """Every needs_review/notes value in a v1 dict, keyed by node path."""
    found = {}

    def visit(node, path):
        flags = {key: node[key] for key in paper_io.FLAGS if key in node}
        if flags:
            found[path] = flags
        for part in node.get('parts') or []:
            visit(part, f'{path}/{part.get("id")}')

    for material_id, material in (data.get('materials') or {}).items():
        visit(material, material_id)
    for question in data.get('questions', []):
        visit(question, question.get('id'))
    return found


def convert(path, write=True):
    """Return a report for one paper.json; write the v2 files when write is true."""
    file = paper_io.paper_path(path)
    report = {'paper': str(file)}
    try:
        data = paper_io.read_json(file)
        if data.get('format') == paper_io.V2:
            # Idempotence: an existing v2 directory must re-split into exactly its own files.
            index, questions, log = paper_io.read_dir(file)
            # Per-unit review records written by the pipeline have no v1 counterpart.
            log = {key: value for key, value in log.items() if key != 'units'}
            if paper_io.split(paper_io.join(index, questions, log)) != (index, questions, log):
                raise paper_io.LayoutError('v2 directory does not round-trip')
            return report | {'action': 'already_v2'}
        index, questions, log = paper_io.split(data)
        if paper_io.join(index, questions, log) != data:
            raise paper_io.LayoutError('split/join round trip differs from the original')
        if (log.get('nodes') or {}) != moved_flags(data) or log['extraction'] != data['extraction']:
            raise paper_io.LayoutError('not every note/status reached log.json')
        report |= {'questions': len(questions), 'log_nodes': len(log.get('nodes') or {})}
        if not write:
            return report | {'action': 'would_convert'}
        paper_io.write_dir(file.parent, index, questions, log)
        if paper_io.load(file.parent) != data:
            raise paper_io.LayoutError('written directory does not load back to the original')
        return report | {'action': 'converted'}
    except (OSError, ValueError) as error:
        return report | {'action': 'error', 'error': str(error)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('paper', nargs='?', type=Path, help='one paper.json or paper directory')
    parser.add_argument('--all', type=Path, metavar='TREE', help='convert every paper.json below TREE')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='report what would be converted; write nothing')
    mode.add_argument('--check', action='store_true', help='verify the round trip of every paper; write nothing')
    args = parser.parse_args()
    if bool(args.paper) == bool(args.all):
        parser.error('give either one paper or --all TREE')
    papers = sorted(args.all.rglob('paper.json')) if args.all else [args.paper]
    counts = {}
    for paper in papers:
        report = convert(paper, write=not (args.dry_run or args.check))
        counts[report['action']] = counts.get(report['action'], 0) + 1
        print(json.dumps(report, ensure_ascii=False), flush=True)
    print(json.dumps({'summary': counts}, ensure_ascii=False))
    sys.exit(1 if counts.get('error') else 0)


if __name__ == '__main__':
    main()
