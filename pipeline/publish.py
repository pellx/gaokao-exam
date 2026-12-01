"""Publish processing results to their own git branch, and merge such a branch back.

  python -I -X utf8 pipeline/publish.py publish [--base main] [--branch NAME] [--no-push]
  python -I -X utf8 pipeline/publish.py merge BRANCH [--into main] [--push]

publish
  Compares parsed/ on disk with the base branch, and creates a new branch on
  top of the base holding exactly one commit. That commit changes only the
  paper directories under parsed/ that differ from the base, plus Index.json,
  which on a result branch is a *delta*: only the papers this batch added,
  updated or removed (format exam-library-index-delta/v1). pipeline/, raw/
  and every other file stay as they are in the base. The working tree, the
  current branch and the real git index are never touched: the commit is
  built in a temporary index. The base branch itself is never moved.

merge
  Builds a merge commit of BRANCH into the target branch: parsed/ changes are
  taken from BRANCH, and the target's full Index.json is updated from the
  delta (papers rows, parsed/ file records, unprocessed raw files, summary).
  Refuses when the branch touches anything but parsed/ and Index.json, or when
  the target changed the same paper directories since the branch was cut.
  Nothing is pushed unless --push is given.
"""
import argparse
import collections
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DELTA = 'exam-library-index-delta/v1'
FULL = 'exam-library-index/v1'
_spec = importlib.util.spec_from_file_location('gaokao_build_index', HERE / 'build_index.py')
index_builder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(index_builder)


class PublishError(RuntimeError):
    pass


def git(root, *args, data=None, env=None):
    result = subprocess.run(['git', *args], cwd=root, input=data, capture_output=True,
                            env={**os.environ, **(env or {})})
    if result.returncode:
        raise PublishError(f'git {" ".join(args)}: {result.stderr.decode("utf-8", "replace").strip()}')
    return result.stdout


def rev(root, name):
    return git(root, 'rev-parse', '--verify', '--quiet', name + '^{commit}').decode().strip()


def paper_dir(name):
    """parsed/<学科>/<年份>/<类型>/<原卷文件名>/... -> that paper directory."""
    parts = PurePosixPath(name).parts
    if len(parts) < 6 or parts[0] != 'parsed':
        raise PublishError(f'Unexpected file outside a paper directory: {name}')
    return '/'.join(parts[:5])


def tree_files(root, commit, prefix='parsed'):
    """{path: (mode, blob)} of the files under prefix in commit."""
    out = git(root, 'ls-tree', '-r', '-z', commit, '--', prefix)
    files = {}
    for entry in filter(None, out.split(b'\0')):
        meta, path = entry.split(b'\t', 1)
        mode, kind, blob = meta.decode().split()
        if kind == 'blob':
            files[path.decode('utf-8')] = (mode, blob)
    return files


def disk_files(root):
    """{path: (mode, blob)} of parsed/ on disk (tracked or untracked, not ignored); blobs are written."""
    out = git(root, 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', 'parsed')
    names = sorted({n for n in out.decode('utf-8').split('\0') if n and (Path(root) / n).is_file()})
    if not names:
        return {}
    blobs = git(root, 'hash-object', '-w', '--stdin-paths', data=('\n'.join(names) + '\n').encode('utf-8'))
    return {name: ('100644', blob) for name, blob in zip(names, blobs.decode().split())}


def commit_tree(root, parent_tree, entries, parents, message):
    """New commit = parent_tree with entries applied ({path: (mode, blob) or None to delete})."""
    with tempfile.TemporaryDirectory() as scratch:
        env = {'GIT_INDEX_FILE': str(Path(scratch) / 'index')}
        git(root, 'read-tree', parent_tree, env=env)
        lines = []
        for path, value in sorted(entries.items()):
            if value is None:
                lines.append(f'0 {"0" * 40}\t{path}')
            else:
                lines.append(f'{value[0]} {value[1]}\t{path}')
        if lines:
            git(root, 'update-index', '--index-info', data=('\n'.join(lines) + '\n').encode('utf-8'), env=env)
        tree = git(root, 'write-tree', env=env).decode().strip()
    args = ['commit-tree', tree]
    for parent in parents:
        args += ['-p', parent]
    return git(root, *args, '-F', '-', data=message.encode('utf-8')).decode().strip()


def write_blob(root, text):
    return git(root, 'hash-object', '-w', '--stdin', data=text.encode('utf-8')).decode().strip()


def dumps(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + '\n'


def describe(delta):
    counts = delta['summary']
    statuses = '、'.join(f'{k} {v}' for k, v in sorted(counts['extraction_status'].items())) or '无'
    return (f'新增 {counts["papers_added"]} 卷，更新 {counts["papers_updated"]} 卷，'
            f'删除 {counts["papers_removed"]} 卷（本批状态：{statuses}）')


# ---------------------------------------------------------------- publish

def changed_dirs(base_files, disk):
    changed = set()
    for name in set(base_files) | set(disk):
        if base_files.get(name, (None, None))[1] != disk.get(name, (None, None))[1]:
            changed.add(paper_dir(name))
    return sorted(changed)


def build_delta(root, base_name, base_commit, base_files, disk, dirs, queue_status):
    added, updated, removed, errors = [], [], [], []
    for directory in dirs:
        paper = f'{directory}/paper.json'
        if paper in disk:
            row, row_errors, _ = index_builder.paper_row(Path(root) / paper, queue_status, root=root)
            (updated if paper in base_files else added).append(row)
            errors.extend(row_errors)
        elif paper in base_files:
            removed.append(paper)
    batch = added + updated
    try:
        code = rev(root, 'HEAD')
    except PublishError:
        code = None
    return {
        'format': DELTA,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'base': {'branch': base_name, 'commit': base_commit},
        'pipeline': {'version': 'pipeline-v2', 'commit': code},
        'summary': {
            'papers_added': len(added), 'papers_updated': len(updated), 'papers_removed': len(removed),
            'extraction_status': dict(collections.Counter(row['extraction_status'] for row in batch)),
            'directories': len(dirs),
        },
        'papers': {'added': added, 'updated': updated, 'removed': removed},
        'errors': errors,
    }


def publish(root=ROOT, base='main', branch=None, push=True, remote='origin', queue_status=None, log=print):
    """Create (and by default push) a result branch. Returns {'branch', 'commit', 'delta'} or None."""
    root = Path(root)
    base_commit = rev(root, base)
    branch = branch or 'results/' + datetime.now().strftime('%Y%m%d-%H%M%S')
    if git(root, 'branch', '--list', branch).strip():
        raise PublishError(f'Branch {branch} already exists')
    git(root, 'check-ref-format', '--branch', branch)
    base_files = tree_files(root, base_commit)
    disk = disk_files(root)
    dirs = changed_dirs(base_files, disk)
    if not dirs:
        log(f'parsed/ is identical to {base}; nothing to publish')
        return None
    if queue_status is None:
        queue_status = index_builder.read_queue_status(root / 'pipeline/state/pipeline.db')
    delta = build_delta(root, base, base_commit, base_files, disk, dirs, queue_status)
    entries = {}
    for name in set(base_files) | set(disk):
        if paper_dir(name) in dirs and base_files.get(name) != disk.get(name):
            entries[name] = disk.get(name)
    entries['Index.json'] = ('100644', write_blob(root, dumps(delta)))
    message = f'处理结果：{describe(delta)}\n\n基于 {base} {base_commit[:10]}；只含 parsed/ 与 Index.json（增量）。\n'
    commit = commit_tree(root, base_commit + '^{tree}', entries, [base_commit], message)
    git(root, 'branch', branch, commit)
    log(f'Created branch {branch} at {commit[:10]}: {describe(delta)}')
    if push:
        git(root, 'push', remote, f'refs/heads/{branch}:refs/heads/{branch}')
        log(f'Pushed {branch} to {remote}')
    return {'branch': branch, 'commit': commit, 'delta': delta}


# ---------------------------------------------------------------- merge

def blob_bytes(root, blobs):
    """{blob: bytes} via one cat-file --batch call."""
    if not blobs:
        return {}
    out = git(root, 'cat-file', '--batch', data=('\n'.join(blobs) + '\n').encode())
    result, position = {}, 0
    for blob in blobs:
        header_end = out.index(b'\n', position)
        _, _, size = out[position:header_end].decode().split()
        start = header_end + 1
        result[blob] = out[start:start + int(size)]
        position = start + int(size) + 1
    return result


def apply_delta(full, delta, new_parsed, dirs, root):
    """Fold a delta into a full index. new_parsed: {path: (mode, blob)} of parsed/ after the merge."""
    if full.get('format') != FULL:
        raise PublishError(f'Target Index.json is not a full index ({full.get("format")!r})')
    if delta.get('format') != DELTA:
        raise PublishError(f'Branch Index.json is not a delta index ({delta.get("format")!r})')
    rows = delta['papers']['added'] + delta['papers']['updated']
    touched = {row['paper_json'] for row in rows} | set(delta['papers']['removed'])
    prefixes = tuple(d + '/' for d in dirs)

    old_rows = {row['paper_json']: row for row in full.get('papers', [])}
    released = {s for p in delta['papers']['removed'] + [r['paper_json'] for r in rows]
                for s in old_rows.get(p, {}).get('source_files', [])}
    papers = [row for row in full.get('papers', []) if row['paper_json'] not in touched] + rows
    papers.sort(key=lambda row: row['paper_json'])

    names = [n for n in new_parsed if n.startswith(prefixes)]
    contents = blob_bytes(root, sorted({new_parsed[n][1] for n in names}))
    exists = new_parsed.__contains__
    records = [{'path': n, 'category': index_builder.category_of(n, exists),
                'bytes': len(contents[new_parsed[n][1]]),
                'sha256': hashlib.sha256(contents[new_parsed[n][1]]).hexdigest()} for n in names]
    files = [f for f in full.get('files', []) if not f['path'].startswith(prefixes)] + records
    files.sort(key=lambda f: (f['category'] != 'raw', f['path']))

    raw = {f['path'] for f in files if f['category'] == 'raw'}
    referenced = {s for row in papers for s in row.get('source_files', [])}
    unprocessed = set(full.get('unprocessed_raw_files', [])) - referenced
    unprocessed |= {s for s in released if s in raw and s not in referenced}
    errors = [e for e in full.get('errors', []) if e.get('path') not in touched] + delta.get('errors', [])

    merged = dict(full)
    merged.update({
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'papers': papers, 'files': files, 'errors': errors,
        'unprocessed_raw_files': sorted(unprocessed),
    })
    if delta.get('pipeline'):
        merged['pipeline'] = {**full.get('pipeline', {}), 'version': delta['pipeline'].get('version')}
    summary = dict(full.get('summary', {}))
    summary.update({
        'processed_papers': len(papers),
        'valid_processed_papers': sum(row['extraction_status'] != 'invalid_json' for row in papers),
        'processed_assets': sum(f['category'] == 'processed_asset' for f in files),
        'indexed_files': len(files), 'unprocessed_raw_files': len(unprocessed),
        'extraction_status': dict(collections.Counter(row['extraction_status'] for row in papers)),
        'queue_status': dict(collections.Counter(row['queue_status'] for row in papers)),
        'index_errors': len(errors),
    })
    merged['summary'] = summary
    return merged


def merge(branch, root=ROOT, into='main', push=False, remote='origin', log=print):
    root = Path(root)
    target = rev(root, f'refs/heads/{into}')
    source = rev(root, branch)
    fork = git(root, 'merge-base', target, source).decode().strip()
    if fork == source:
        raise PublishError(f'{branch} is already merged into {into}')
    changes = git(root, 'diff', '--name-only', '-z', fork, source).decode('utf-8').split('\0')
    stray = [n for n in changes if n and n != 'Index.json' and not n.startswith('parsed/')]
    if stray:
        raise PublishError(f'{branch} changes files outside parsed/ and Index.json: {stray[:10]}')
    branch_dirs = sorted({paper_dir(n) for n in changes if n.startswith('parsed/')})
    theirs = git(root, 'diff', '--name-only', '-z', fork, target, '--', 'parsed').decode('utf-8').split('\0')
    conflicts = sorted(set(branch_dirs) & {paper_dir(n) for n in theirs if n})
    if conflicts:
        raise PublishError(f'{into} also changed these paper directories since {branch} was cut: {conflicts[:10]}')

    delta = json.loads(git(root, 'show', f'{source}:Index.json'))
    full = json.loads(git(root, 'show', f'{target}:Index.json'))
    branch_files, target_files = tree_files(root, source), tree_files(root, target)
    entries = {}
    for name in set(branch_files) | set(target_files):
        if name.startswith(tuple(d + '/' for d in branch_dirs)) and branch_files.get(name) != target_files.get(name):
            entries[name] = branch_files.get(name)
    new_parsed = {n: v for n, v in {**target_files, **entries}.items() if v is not None}
    merged = apply_delta(full, delta, new_parsed, branch_dirs, root)
    entries['Index.json'] = ('100644', write_blob(root, dumps(merged)))
    message = f'合并处理结果 {branch}：{describe(delta)}\n'
    commit = commit_tree(root, target + '^{tree}', entries, [target, source], message)

    head = subprocess.run(['git', 'symbolic-ref', '--quiet', 'HEAD'], cwd=root, capture_output=True)
    if head.returncode == 0 and head.stdout.decode().strip() == f'refs/heads/{into}':
        git(root, 'merge', '--ff-only', commit)       # updates the checked-out files too
    else:
        git(root, 'update-ref', f'refs/heads/{into}', commit, target)
    log(f'Merged {branch} into {into} at {commit[:10]}: {describe(delta)}')
    if push:
        git(root, 'push', remote, f'refs/heads/{into}:refs/heads/{into}')
        log(f'Pushed {into} to {remote}')
    return commit


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    one = commands.add_parser('publish', help='commit parsed/ changes to a new result branch')
    one.add_argument('--base', default='main', help='branch the result branch starts from (default main)')
    one.add_argument('--branch', help='name of the new branch (default results/<time>)')
    one.add_argument('--no-push', action='store_true', help='create the branch locally only')
    one.add_argument('--remote', default='origin')
    two = commands.add_parser('merge', help='merge a result branch, folding its delta into the full Index.json')
    two.add_argument('branch')
    two.add_argument('--into', default='main')
    two.add_argument('--push', action='store_true')
    two.add_argument('--remote', default='origin')
    args = parser.parse_args()
    try:
        if args.command == 'publish':
            publish(base=args.base, branch=args.branch, push=not args.no_push, remote=args.remote)
        else:
            merge(args.branch, into=args.into, push=args.push, remote=args.remote)
    except PublishError as error:
        sys.exit(f'publish: {error}')


if __name__ == '__main__':
    main()
