"""Publish processing results to their own git branch, and merge such a branch back.

  python -I -X utf8 pipeline/publish.py publish [--base main] [--branch NAME] [--no-push]
  python -I -X utf8 pipeline/publish.py merge BRANCH [--into main] [--push]

publish
  Compares parsed/ on disk with the base branch, and creates a new branch on
  top of the base holding exactly one commit. That commit changes only the
  paper directories under parsed/ that differ from the base, plus Index.json,
  which on a result branch is a *delta* (format exam-library-index-delta/v2):
  only the papers this batch added, updated or removed, each as a paper node
  of the same shape as in the full index, plus a batch summary. pipeline/,
  raw/ and every other file stay as they are in the base. The working tree,
  the current branch and the real git index are never touched: the commit is
  built in a temporary index. The base branch itself is never moved.

merge
  Builds a merge commit of BRANCH into the target branch: parsed/ changes are
  taken from BRANCH, and Index.json is rebuilt in full (exam-library-index/v2)
  from the merged commit's own content (parsed/ and pipeline/manifests/; raw/
  is not needed). Refuses when the branch touches anything but parsed/ and
  Index.json, when the target changed the same paper directories since the
  branch was cut, or when the branch's delta does not describe exactly the
  paper directories the branch changes. Nothing is pushed unless --push is given.
"""
import argparse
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
_spec = importlib.util.spec_from_file_location('gaokao_build_index', HERE / 'build_index.py')
index_builder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(index_builder)
DELTA = index_builder.DELTA_FORMAT
FULL = index_builder.FORMAT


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
    directory = index_builder.paper_dir(name)
    if directory is None:
        raise PublishError(f'Unexpected file outside a paper directory: {name}')
    return directory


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


def make_tree(root, parent_tree, entries):
    """New tree = parent_tree with entries applied ({path: (mode, blob) or None to delete})."""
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
        return git(root, 'write-tree', env=env).decode().strip()


def commit_tree(root, tree, parents, message):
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
    statuses = '、'.join(f'{k} {v}' for k, v in counts['status'].items() if v) or '无'
    return (f'新增 {counts["added"]} 卷，更新 {counts["updated"]} 卷，'
            f'删除 {counts["removed"]} 卷（本批状态：{statuses}）')


# ---------------------------------------------------------------- publish

def changed_dirs(base_files, disk):
    changed = set()
    for name in set(base_files) | set(disk):
        if base_files.get(name, (None, None))[1] != disk.get(name, (None, None))[1]:
            changed.add(paper_dir(name))
    return sorted(changed)


def build_delta(root, base_name, base_commit, base_files, disk, dirs):
    """The delta Index.json of one batch; paper nodes are built exactly as in the full index."""
    names = sorted(disk)
    sizes = index_builder.blob_sizes(root, [disk[name][1] for name in names])
    ws = index_builder.Workspace(root, {name: (size, disk[name][1])
                                        for name, size in zip(names, sizes)}, None)
    manifests = index_builder.load_manifests(ws)
    added, updated, removed, incomplete = [], [], [], []
    for directory in dirs:
        paper = f'{directory}/paper.json'
        if paper in disk:
            node = index_builder.node_for_dir(ws, manifests, directory)
            (updated if paper in base_files else added).append(node)
        elif paper in base_files:
            removed.append({'entry_key': base_paper_id(root, base_commit, directory), 'path': directory})
        else:
            incomplete.append(directory)
    batch = added + updated
    try:
        head = rev(root, 'HEAD')
    except PublishError:
        head = None
    summary = index_builder.tally(batch)
    return {
        'format': DELTA,
        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'generated_from': {'kind': 'working_tree', 'head': head},
        'base': {'branch': base_name, 'commit': base_commit},
        'pipeline': index_builder.PIPELINE,
        'summary': {
            'added': len(added), 'updated': len(updated), 'removed': len(removed),
            'incomplete': len(incomplete), 'directories': len(dirs),
            'status': {s: summary[s] for s in index_builder.RESULT_STATUSES + ('invalid',)},
            'questions': summary['questions'],
            'processing': index_builder.processing_summary(batch),
        },
        'papers': {'added': added, 'updated': updated, 'removed': removed},
        'incomplete': incomplete,
    }


def base_paper_id(root, commit, directory):
    try:
        return json.loads(git(root, 'show', f'{commit}:{directory}/paper.json')).get('paper', {}).get('id')
    except (PublishError, ValueError):
        return None


def publish(root=ROOT, base='main', branch=None, push=True, remote='origin', log=print):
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
    delta = build_delta(root, base, base_commit, base_files, disk, dirs)
    entries = {}
    for name in set(base_files) | set(disk):
        if paper_dir(name) in dirs and base_files.get(name) != disk.get(name):
            entries[name] = disk.get(name)
    entries['Index.json'] = ('100644', write_blob(root, dumps(delta)))
    message = f'处理结果：{describe(delta)}\n\n基于 {base} {base_commit[:10]}；只含 parsed/ 与 Index.json（增量）。\n'
    commit = commit_tree(root, make_tree(root, base_commit + '^{tree}', entries), [base_commit], message)
    git(root, 'branch', branch, commit)
    log(f'Created branch {branch} at {commit[:10]}: {describe(delta)}')
    if push:
        git(root, 'push', remote, f'refs/heads/{branch}:refs/heads/{branch}')
        log(f'Pushed {branch} to {remote}')
    return {'branch': branch, 'commit': commit, 'delta': delta}


# ---------------------------------------------------------------- merge

def check_delta(delta, ws, branch_dirs, merged_parsed):
    """The delta must list exactly the paper directories the branch changes, with the same content."""
    if delta.get('format') != DELTA:
        raise PublishError(f'Branch Index.json is not a {DELTA} delta ({delta.get("format")!r}); publish it again')
    papers = delta.get('papers') or {}
    listed = {}
    for group in ('added', 'updated', 'removed'):
        for node in papers.get(group) or []:
            path = node.get('path') if group == 'removed' else (node.get('result') or {}).get('path')
            listed.setdefault(path, []).append(group)
    for path in delta.get('incomplete') or []:
        listed.setdefault(path, []).append('incomplete')
    problems = [f'{p}: listed as {"/".join(g)}' for p, g in sorted(listed.items(), key=str) if len(g) > 1]
    problems += [f'{p}: changed but not in the delta' for p in branch_dirs if p not in listed]
    problems += [f'{p}: in the delta but not changed' for p in sorted(listed, key=str) if p not in branch_dirs]
    for path, groups in sorted(listed.items(), key=str):
        if path not in branch_dirs or len(groups) > 1:
            continue
        has_paper = f'{path}/paper.json' in merged_parsed
        if groups[0] in ('added', 'updated') and not has_paper:
            problems.append(f'{path}: listed as {groups[0]} but has no paper.json')
        elif groups[0] in ('removed', 'incomplete') and has_paper:
            problems.append(f'{path}: listed as {groups[0]} but has a paper.json')
    nodes = {(n.get('result') or {}).get('path'): n for g in ('added', 'updated') for n in papers.get(g) or []}
    for path, node in sorted(nodes.items(), key=str):
        if path not in branch_dirs or f'{path}/paper.json' not in merged_parsed:
            continue
        info = index_builder.describe_result(ws, path)
        if node['result'].get('content_digest') != info['digest']:
            problems.append(f'{path}: delta content_digest does not match the branch content')
        if node.get('status') != info['status'] or node.get('entry_key') != info['id']:
            problems.append(f'{path}: delta status/entry_key does not match the branch content')
    if problems:
        raise PublishError('Delta Index.json does not match the branch: ' + '; '.join(problems[:10]))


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

    try:
        delta = json.loads(git(root, 'show', f'{source}:Index.json'))
    except (PublishError, ValueError) as error:
        raise PublishError(f'{branch} has no readable delta Index.json: {error}')
    branch_files, target_files = tree_files(root, source), tree_files(root, target)
    entries = {}
    for name in set(branch_files) | set(target_files):
        if name.startswith(tuple(d + '/' for d in branch_dirs)) and branch_files.get(name) != target_files.get(name):
            entries[name] = branch_files.get(name)
    merged_parsed = {n for n, v in {**target_files, **entries}.items() if v is not None}
    tree = make_tree(root, target + '^{tree}', entries)
    origin = {'kind': 'merge', 'into': into, 'branch': branch, 'parents': [target, source]}
    try:
        with index_builder.git_workspace(root, tree, origin=origin) as ws:
            check_delta(delta, ws, branch_dirs, merged_parsed)
            full = index_builder.build(ws)
    except index_builder.BuildError as error:
        raise PublishError(str(error))
    tree = make_tree(root, tree, {'Index.json': ('100644', write_blob(root, dumps(full)))})
    message = f'合并处理结果 {branch}：{describe(delta)}\n\nIndex.json 由合并后的内容全量重建（{FULL}）。\n'
    commit = commit_tree(root, tree, [target, source], message)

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
    two = commands.add_parser('merge', help='merge a result branch and rebuild the full Index.json from the merged content')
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
