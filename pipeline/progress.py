"""Report how many catalog papers have been processed, and to what status.

Run from the project root:  python3 -I -X utf8 pipeline/progress.py [--json] [--commit REV]

This is a view of the same data as Index.json, computed by pipeline/build_index.py
from the working tree (or from a commit with --commit), never by reading
Index.json itself:
  * the total is the catalog, pipeline/manifests/papers_catalog.json (one entry per paper);
  * what has been processed, and its status, comes from reading parsed/
    through paper_io (v1 paper.json and v2 directories alike).

Matching: a catalog entry's key is "year|kind|region_or_school|subject|variant",
which is exactly how paper.id is written in parsed/. A parsed paper counts only
when its paper.id equals a catalog key. Anything else is listed as an anomaly,
never fitted onto a catalog entry by guesswork.
"""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))  # -I keeps the script directory off sys.path
import build_index  # noqa: E402

STATUSES = ('verified', 'needs_review', 'draft')


def row(group, tally):
    return {'group': group, 'total': tally['total'], 'produced': tally['processed'],
            **{s: tally[s] for s in STATUSES}, 'other': tally['invalid'],
            'unprocessed': tally['unprocessed'], 'no_original': tally['no_original']}


def report(index):
    summary, anomalies = index['summary'], index['anomalies']
    return {
        'sources': {'total': build_index.CATALOG, 'progress': 'parsed/ via paper_io (pipeline/build_index.py)',
                    'generated_from': index['generated_from']},
        'match_key': 'catalog year|kind|region_or_school|subject|variant == parsed paper.id',
        'catalog_entries': summary['overall']['total'],
        'parsed_papers_found': summary['results']['with_paper_json'],
        'parsed_layouts': summary['results']['formats'],
        'parsed_status_all': summary['results']['statuses'],
        'parsed_matched': summary['results']['in_tree'] + sum(len(v) - 1 for v in anomalies['duplicate_results'].values()),
        'overall': row('全部', summary['overall']),
        'by_year': [row(k, v) for k, v in summary['by_year'].items()],
        'by_subject': [row(k, v) for k, v in summary['by_subject'].items()],
        'by_kind': [row(k, v) for k, v in summary['by_kind'].items()],
        'anomalies': {
            'unreadable': anomalies['unreadable_results'],
            'incomplete': anomalies['incomplete_results'],
            'unmatched': anomalies['unmatched_results'],
            'unmatched_copy_groups': dict(sorted(Counter(u['copy_of_catalog_key'] for u in anomalies['unmatched_results']
                                                         if u['copy_of_catalog_key']).items())),
            'duplicates': anomalies['duplicate_results'],
            'duplicate_catalog_keys': anomalies['duplicate_catalog_keys'],
            'inconsistent_metadata': anomalies['inconsistent_metadata'],
        },
    }


def build(root=ROOT, commit=None):
    if commit:
        with build_index.git_workspace(root, commit) as ws:
            return report(build_index.build(ws))
    return report(build_index.build(build_index.disk_workspace(root)))


def pct(part, whole):
    return f'{100 * part / whole:5.1f}%' if whole else '   - '


def width(text):
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in str(text))


def pad(text, size):
    return str(text) + ' ' * max(0, size - width(text))


def table(title, rows, label):
    head = [label, '总数', '已产出', '完成(verified)', 'needs_review', 'draft', '其他', '未处理', '其中无原卷']
    body = []
    for r in rows:
        t = r['total']
        cell = lambda n: f'{n} ({pct(n, t).strip()})'
        body.append([r['group'], str(t), cell(r['produced']), cell(r['verified']),
                     cell(r['needs_review']), cell(r['draft']), cell(r['other']), cell(t - r['produced']),
                     cell(r['no_original'])])
    sizes = [max(width(x) for x in col) for col in zip(head, *body)]
    line = lambda cells: '  '.join(pad(c, s) for c, s in zip(cells, sizes)).rstrip()
    out = [f'== {title} ==', line(head), line(['-' * s for s in sizes])]
    out.extend(line(row) for row in body)
    return '\n'.join(out)


def render(report):
    a = report['anomalies']
    out = [
        f'总数来源: {report["sources"]["total"]} ({report["catalog_entries"]} 条); 进度来源: 读取 parsed/ (paper_io); '
        f'内容: {json.dumps(report["sources"]["generated_from"], ensure_ascii=False)}',
        f'匹配键: {report["match_key"]}',
        f'parsed/ 中 paper.json: {report["parsed_papers_found"]} 份 '
        f'(格式 {report["parsed_layouts"]}; 状态 {report["parsed_status_all"]}); '
        f'匹配到 catalog: {report["parsed_matched"]} 份; 未匹配: {len(a["unmatched"])} 份; 无法读取: {len(a["unreadable"])} 份',
        '百分比均以该行 catalog 总数为分母; 只有匹配到 catalog 的卷子计入下表。',
        '',
        table('总体', [report['overall']], '范围'), '',
        table('按年份', report['by_year'], '年份'), '',
        table('按学科', report['by_subject'], '学科'), '',
        table('按类型', report['by_kind'], '类型'), '',
        '== 匹配异常 ==',
    ]
    out.append(f'-- 无法读取的 paper.json: {len(a["unreadable"])}')
    out.extend(f'   {u["path"]}: {u["error"]}' for u in a['unreadable'])
    out.append(f'-- 只有 assets/、没有 paper.json 的结果目录 (不计入进度): {len(a["incomplete"])}')
    out.extend(f'   {u["path"]} ({u["files"]} 个文件)' for u in a['incomplete'])
    out.append(f'-- 多份 parsed 对应同一 catalog 条目: {len(a["duplicates"])}')
    for key, paths in a['duplicates'].items():
        out.append(f'   {key}')
        out.extend(f'      {p}' for p in paths)
    out.append(f'-- catalog 内部重复键: {len(a["duplicate_catalog_keys"])}')
    out.extend(f'   {k}: catalog 下标 {v}' for k, v in a['duplicate_catalog_keys'].items())
    out.append(f'-- parsed 中匹配不到 catalog 的: {len(a["unmatched"])} 份 '
               f'(状态 {dict(Counter(u["status"] for u in a["unmatched"]))}; 未计入上表)')
    for u in a['unmatched']:
        hint = f'  [去掉 copy 后缀即 catalog 键 {u["copy_of_catalog_key"]}]' if u['copy_of_catalog_key'] else ''
        out.append(f'   {u["status"]:<12} {u["id"]}  {u["path"]}{hint}')
    if a['unmatched_copy_groups']:
        out.append(f'   其中带 copy-NN 后缀、去后缀可对应 catalog 的: '
                   f'{sum(a["unmatched_copy_groups"].values())} 份, 涉及 {len(a["unmatched_copy_groups"])} 个 catalog 条目 '
                   f'(这些条目本身在 parsed/ 中没有无后缀的卷子; 未自动归并)')
    out.append(f'-- 元数据自相矛盾 (paper.id / paper 字段 / 目录): {len(a["inconsistent_metadata"])}')
    for item in a['inconsistent_metadata']:
        out.append(f'   {item["path"]}: ' + '; '.join(item['problems']))
    return '\n'.join(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--json', action='store_true', help='print the report as JSON')
    parser.add_argument('--commit', help='report on a commit (or tree-ish) instead of the working tree')
    parser.add_argument('--root', type=Path, default=ROOT, help='project root (default: this checkout)')
    args = parser.parse_args()
    try:
        result = build(args.root, args.commit)
    except build_index.BuildError as error:
        sys.exit(f'progress: {error}')
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render(result))


if __name__ == '__main__':
    main()
