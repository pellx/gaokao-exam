"""Report how many catalog papers have been processed, and to what status.

Run from the project root:  python3 -I -X utf8 pipeline/progress.py [--json]

Sources, deliberately limited:
  * the total comes only from Index.json["catalog"] (one entry per paper);
  * what has been processed, and its status, comes only from reading parsed/
    through paper_io (v1 paper.json and v2 directories alike). The processing
    fields of Index.json (papers, summary, extraction_status, queue_status ...)
    are never read.

Matching: a catalog entry's key is "year|kind|region_or_school|subject|variant",
which is exactly how paper.id is written in parsed/. A parsed paper counts only
when its paper.id equals a catalog key. Anything else is listed as an anomaly,
never fitted onto a catalog entry by guesswork.
"""
import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))  # -I keeps the script directory off sys.path
import paper_io  # noqa: E402

STATUSES = ('verified', 'needs_review', 'draft')
RANK = {'verified': 0, 'needs_review': 1, 'draft': 2}
KINDS = ('零模', '一模', '二模', '三模')
COPY = re.compile(r'^(.*)\|copy-\d+$')


def catalog_key(entry):
    return '|'.join(str(entry.get(field) if entry.get(field) is not None else '')
                    for field in ('year', 'kind', 'region_or_school', 'subject', 'variant'))


def read_parsed(parsed_dir):
    papers, unreadable = [], []
    for path in sorted(parsed_dir.rglob('paper.json')):
        rel = path.relative_to(parsed_dir.parent).as_posix()
        try:
            data = paper_io.load(path)
        except (OSError, ValueError) as error:
            unreadable.append({'path': rel, 'error': str(error)})
            continue
        meta = data.get('paper') or {}
        papers.append({
            'path': rel,
            'id': meta.get('id'),
            'title': meta.get('title'),
            'year': meta.get('year'),
            'kind': meta.get('kind'),
            'subject': meta.get('subject'),
            'status': paper_io.status(path) or 'unknown',
            'layout': 'v2' if paper_io.read_json(path).get('format') == paper_io.V2 else 'v1',
        })
    return papers, unreadable


def consistency(paper):
    """Disagreements between paper.id, the paper's own fields and its directory."""
    problems = []
    parts = (paper['id'] or '').split('|')
    if len(parts) != 5:
        return [f'paper.id is not year|kind|region|subject|variant: {paper["id"]!r}']
    year, kind, _, subject, _ = parts
    if str(paper['year']) != year:
        problems.append(f'paper.year={paper["year"]} but id year={year}')
    if paper['kind'] != kind:
        problems.append(f'paper.kind={paper["kind"]} but id kind={kind}')
    if paper['subject'] != subject:
        problems.append(f'paper.subject={paper["subject"]} but id subject={subject}')
    dirs = paper['path'].split('/')
    if len(dirs) >= 6 and dirs[0] == 'parsed':
        if (dirs[1], dirs[2], dirs[3]) != (subject, year, kind):
            problems.append(f'directory {dirs[1]}/{dirs[2]}/{dirs[3]} but id says {subject}/{year}/{kind}')
    return problems


def blank():
    return {'total': 0, 'produced': 0, **{s: 0 for s in STATUSES}, 'other': 0}


def build(index_path, parsed_dir):
    catalog = json.loads(index_path.read_text(encoding='utf-8'))['catalog']
    by_key = defaultdict(list)
    for position, entry in enumerate(catalog):
        by_key[catalog_key(entry)].append(position)
    duplicate_catalog_keys = {k: v for k, v in by_key.items() if len(v) > 1}

    papers, unreadable = read_parsed(parsed_dir)
    matched = defaultdict(list)  # catalog key -> parsed papers
    unmatched = []
    for paper in papers:
        if paper['id'] in by_key:
            matched[paper['id']].append(paper)
        else:
            unmatched.append(paper)

    # One status per catalog entry; if several parsed papers hit the same entry
    # (listed below as duplicates) the best status is taken.
    entry_status = {}
    for key, hits in matched.items():
        entry_status[key] = min((p['status'] for p in hits), key=lambda s: RANK.get(s, 9))

    groups = {'overall': defaultdict(blank), 'year': defaultdict(blank),
              'subject': defaultdict(blank), 'kind': defaultdict(blank)}
    for entry in catalog:
        key = catalog_key(entry)
        status = entry_status.get(key)
        for name, value in (('overall', '全部'), ('year', str(entry.get('year'))),
                            ('subject', entry.get('subject')), ('kind', entry.get('kind'))):
            row = groups[name][value]
            row['total'] += 1
            if status is not None:
                row['produced'] += 1
                row[status if status in STATUSES else 'other'] += 1

    def ordered(name):
        rows = groups[name]
        if name == 'kind':
            keys = [k for k in KINDS if k in rows] + sorted(k for k in rows if k not in KINDS)
        elif name == 'subject':
            keys = sorted(rows, key=lambda k: (-rows[k]['total'], k))
        else:
            keys = sorted(rows)
        return [{'group': k, **rows[k]} for k in keys]

    unmatched_rows = []
    for paper in unmatched:
        hint = None
        copy = COPY.match(paper['id'] or '')
        if copy and copy.group(1) + '|' in by_key:
            hint = copy.group(1) + '|'
        unmatched_rows.append({**paper, 'copy_of_catalog_key': hint})
    copy_groups = Counter(row['copy_of_catalog_key'] for row in unmatched_rows if row['copy_of_catalog_key'])

    return {
        'sources': {'total': f'{index_path.name}:catalog', 'progress': f'{parsed_dir.name}/ via paper_io'},
        'match_key': 'catalog year|kind|region_or_school|subject|variant == parsed paper.id',
        'catalog_entries': len(catalog),
        'parsed_papers_found': len(papers) + len(unreadable),
        'parsed_layouts': dict(Counter(p['layout'] for p in papers)),
        'parsed_status_all': dict(Counter(p['status'] for p in papers)),
        'parsed_matched': sum(len(v) for v in matched.values()),
        'overall': ordered('overall')[0],
        'by_year': ordered('year'),
        'by_subject': ordered('subject'),
        'by_kind': ordered('kind'),
        'anomalies': {
            'unreadable': unreadable,
            'unmatched': unmatched_rows,
            'unmatched_copy_groups': dict(sorted(copy_groups.items())),
            'duplicates': {k: [p['path'] for p in v] for k, v in sorted(matched.items()) if len(v) > 1},
            'duplicate_catalog_keys': duplicate_catalog_keys,
            'inconsistent_metadata': [{'path': p['path'], 'id': p['id'], 'problems': consistency(p)}
                                      for p in papers if consistency(p)],
        },
    }


def pct(part, whole):
    return f'{100 * part / whole:5.1f}%' if whole else '   - '


def width(text):
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in str(text))


def pad(text, size):
    return str(text) + ' ' * max(0, size - width(text))


def table(title, rows, label):
    head = [label, '总数', '已产出', '完成(verified)', 'needs_review', 'draft', '其他', '未处理']
    body = []
    for r in rows:
        t = r['total']
        cell = lambda n: f'{n} ({pct(n, t).strip()})'
        body.append([r['group'], str(t), cell(r['produced']), cell(r['verified']),
                     cell(r['needs_review']), cell(r['draft']), cell(r['other']), cell(t - r['produced'])])
    sizes = [max(width(x) for x in col) for col in zip(head, *body)]
    line = lambda cells: '  '.join(pad(c, s) for c, s in zip(cells, sizes)).rstrip()
    out = [f'== {title} ==', line(head), line(['-' * s for s in sizes])]
    out.extend(line(row) for row in body)
    return '\n'.join(out)


def render(report):
    a = report['anomalies']
    out = [
        f'总数来源: Index.json catalog ({report["catalog_entries"]} 条); 进度来源: 读取 parsed/ (paper_io)',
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
    parser.add_argument('--index', type=Path, default=ROOT / 'Index.json')
    parser.add_argument('--parsed', type=Path, default=ROOT / 'parsed')
    args = parser.parse_args()
    report = build(args.index, args.parsed)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render(report))


if __name__ == '__main__':
    main()
