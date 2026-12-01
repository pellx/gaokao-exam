"""From the local parse to extraction units: line numbering, outline plan, regions.

Standard library only. Coordinates are pixels of the 210-dpi page render.
"""
import re

ANCHOR = re.compile(r'^\s*(\d{1,3})\s*[.．、](?!\s*\d)')
NUMERIC = re.compile(r'^\d{1,3}$')
NOISE = '非试题内容'
PAD = 8


def has_content(text):
    return any(character.isalnum() for character in text)


def _center(box):
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def _rows(items):
    """Group items whose vertical centres align into rows; rows top-down, items left-right."""
    rows = []
    for item in sorted(items, key=lambda i: _center(i['bbox'])[1]):
        box = item['bbox']
        if rows:
            head = rows[-1][0]['bbox']
            if abs(_center(box)[1] - _center(head)[1]) <= min(box[3] - box[1], head[3] - head[1]) * .42:
                rows[-1].append(item)
                continue
        rows.append([item])
    return [item for row in rows for item in sorted(row, key=lambda i: i['bbox'][0])]


def page_layout(lines, width, height):
    """Detect a two-column page from its text lines.

    Beijing papers are usually A3 landscape, two A4 columns side by side. A page
    counts as two-column when few lines cross the centre gutter and both halves
    carry text; portrait pages need a stricter test because a 2x2 option grid
    also leaves text on both halves.
    """
    middle, slack = width / 2, width * .04
    crossing = [line for line in lines if line['bbox'][0] < middle - slack and line['bbox'][2] > middle + slack]
    rest = [line for line in lines if line not in crossing]
    left = sum(_center(line['bbox'])[0] < middle for line in rest)
    right = len(rest) - left
    count = len(lines)
    if width > height * 1.1:
        two = count >= 6 and len(crossing) <= .15 * count and min(left, right) >= .2 * count
    else:
        two = count >= 6 and len(crossing) <= .05 * count and min(left, right) >= .3 * count
    return {'two_column': two, 'middle': middle, 'slack': slack}


def column(box, layout):
    if not layout['two_column']:
        return 0
    middle, slack = layout['middle'], layout['slack']
    if box[0] < middle - slack and box[2] > middle + slack:
        return 0
    return 1 if _center(box)[0] < middle else 2


def reading_order(items, layout):
    """Order lines and figure boxes of one page as a reader would.

    On a two-column page, items crossing the gutter (titles, wide figures) split
    the page into bands; each band is read left column first, then right.
    """
    for item in items:
        item['col'] = column(item['bbox'], layout)
    if not layout['two_column']:
        return _rows(items)
    crossers = _rows([item for item in items if item['col'] == 0])
    bands = [[] for _ in range(len(crossers) + 1)]
    for item in items:
        if item['col']:
            y = _center(item['bbox'])[1]
            bands[sum(_center(c['bbox'])[1] < y for c in crossers)].append(item)
    ordered = []
    for number, band in enumerate(bands):
        ordered += _rows([i for i in band if i['col'] == 1]) + _rows([i for i in band if i['col'] == 2])
        if number < len(crossers):
            ordered.append(crossers[number])
    return ordered


def number_lines(bundle):
    """Number every text line L1..Ln in reading order across all pages and sources.

    Returns (lines, figures, pages). Each figure/table candidate is anchored to
    the closest preceding line in reading order (the following line when it
    comes first), and travels with whichever range owns that line.
    """
    lines, figures, pages, sequence = [], [], {}, []
    for page in sorted(bundle['pages'], key=lambda p: (p['source'], p['page'])):
        width, height = page['size_px']
        page_lines = [{'kind': 'line', 'text': line['text'], 'bbox': list(line['bbox'])}
                      for line in page['lines'] if line['text'].strip()]
        layout = page_layout(page_lines, width, height)
        boxes = [{'kind': 'figure', **figure} for figure in page.get('figures', [])]
        boxes += [{'kind': 'table', **table} for table in page.get('tables', [])]
        for item in reading_order(page_lines + boxes, layout):
            item.update(source=page['source'], page=page['page'], route=page['route'])
            sequence.append(item)
        extent = {}
        for col in (0, 1, 2):
            members = [line for line in page_lines if col == 0 or line['col'] == col]
            if members:
                x0, x1 = min(l['bbox'][0] for l in members), max(l['bbox'][2] for l in members)
                if col == 1:
                    x1 = max(x1, layout['middle'])
                elif col == 2:
                    x0 = min(x0, layout['middle'])
                extent[col] = (x0, x1)
        pages[(page['source'], page['page'])] = {**layout, 'extent': extent, 'size_px': page['size_px'],
                                                 'size_pt': page['size_pt'], 'image': page['image'],
                                                 'image_sha256': page['image_sha256'], 'route': page['route']}
    previous = None
    pending = []
    for order, item in enumerate(sequence):
        item['order'] = order
        if item['kind'] == 'line':
            item['n'] = len(lines)
            item['id'] = f'L{item["n"] + 1}'
            lines.append(item)
            for waiting in pending:
                waiting['anchor'] = item['n']
            pending, previous = [], item
        else:
            item['id'] = f'af{len(figures) + 1:03d}' if item['kind'] == 'figure' else f't{len(figures) + 1:03d}'
            figures.append(item)
            if previous is None:
                pending.append(item)
            else:
                item['anchor'] = previous['n']
    return lines, [figure for figure in figures if 'anchor' in figure], pages


def _span(entry, index):
    if not isinstance(entry, dict):
        return None
    start, end = index.get(entry.get('start')), index.get(entry.get('end'))
    if start is None or end is None or start > end:
        return None
    return range(start, end + 1)


def _compress(numbers, lines):
    spans, start = [], None
    for position, number in enumerate(numbers):
        if start is None:
            start = number
        if position + 1 == len(numbers) or numbers[position + 1] != number + 1:
            spans.append(lines[start]['id'] if start == number else f'{lines[start]["id"]}–{lines[number]["id"]}')
            start = None
    return '、'.join(spans[:20]) + ('…' if len(spans) > 20 else '')


def make_plan(outline, lines):
    """Check an outline against the numbered lines and turn it into a plan.

    Returns (plan, problems). A plan is only usable when problems is empty.
    Label gaps that look genuine are not problems; they become findings on the
    neighbouring units so that a reviewer confirms them against the page.
    """
    problems = []
    index = {line['id']: line['n'] for line in lines}
    owner = [None] * len(lines)
    overlaps = {}

    def claim(kind, name, entry):
        span = _span(entry, index)
        if span is None:
            problems.append(f'{kind} {name} 的行号范围无效：{entry!r}'[:200])
            return []
        kept = []
        for number in span:
            if owner[number] == NOISE:
                continue  # watermark fragments may sit inside a question's range
            if owner[number] is None:
                owner[number] = f'{kind} {name}'
            else:
                overlaps.setdefault((owner[number], f'{kind} {name}'), []).append(number)
            kept.append(number)
        return kept

    def entries(name):
        value = outline.get(name) or []
        if not isinstance(value, list):
            problems.append(f'{name} 不是数组')
            return []
        return value

    for entry in entries('non_content'):
        for number in _span(entry, index) or []:
            owner[number] = NOISE
        if _span(entry, index) is None:
            problems.append(f'非试题内容的行号范围无效：{entry!r}'[:200])
    materials, option_sets, units = {}, {}, []
    for number, entry in enumerate(entries('materials'), 1):
        source_id = str(entry.get('id')) if isinstance(entry, dict) else str(number)
        material_id = f'm{number:03d}'
        kind = entry.get('kind') if isinstance(entry, dict) else None
        materials[source_id] = {'id': material_id, 'kind': 'material', 'lines': claim('材料', source_id, entry),
                                'material_kind': kind if kind in MATERIAL_KINDS else 'other'}
    for number, entry in enumerate(entries('option_sets'), 1):
        source_id = str(entry.get('id')) if isinstance(entry, dict) else str(number)
        option_sets[source_id] = {'id': f'o{number:03d}', 'kind': 'option_set',
                                  'lines': claim('共用选项', source_id, entry)}
    for entry in entries('units'):
        label = str(entry.get('label', '')).strip() if isinstance(entry, dict) else ''
        if not label:
            problems.append(f'题目缺少 label：{entry!r}'[:200])
            continue
        unit = {'kind': 'question', 'label': label, 'lines': claim('题', label, entry), 'answer_lines': []}
        refs = entry.get('materials') or []
        unit['materials'] = []
        for ref in refs if isinstance(refs, list) else [refs]:
            if str(ref) in materials:
                unit['materials'].append(materials[str(ref)]['id'])
            else:
                problems.append(f'题 {label} 引用了未定义的材料 {ref}')
        if entry.get('option_set') is not None:
            if str(entry['option_set']) in option_sets:
                unit['option_set'] = option_sets[str(entry['option_set'])]['id']
            else:
                problems.append(f'题 {label} 引用了未定义的共用选项 {entry["option_set"]}')
        units.append(unit)
    if not units:
        problems.append('没有任何题目')
    by_label = {}
    for unit in units:
        if unit['label'] in by_label:
            problems.append(f'题号 {unit["label"]} 重复')
        by_label[unit['label']] = unit
    for entry in entries('answers'):
        labels = entry.get('labels', [entry.get('label')]) if isinstance(entry, dict) else []
        labels = [str(label) for label in (labels if isinstance(labels, list) else [labels]) if label is not None]
        span = claim('答案', '/'.join(labels), entry)
        if not labels:
            problems.append(f'答案范围没有对应题号：{entry!r}'[:200])
        for label in labels:
            if label in by_label:
                by_label[label]['answer_lines'] += span
            else:
                problems.append(f'答案指向不存在的题号 {label}')
    headers = [claim('卷首/大题说明', '', entry) for entry in entries('headers')]
    for (first, second), numbers in list(overlaps.items())[:10]:
        problems.append(f'{_compress(numbers, lines)} 同时属于 {first} 和 {second}')
    uncovered = [line['n'] for line in lines if owner[line['n']] is None and has_content(line['text'])]
    if uncovered:
        problems.append(f'这些行没有归属：{_compress(uncovered, lines)}')

    units.sort(key=lambda unit: unit['lines'][0] if unit['lines'] else len(lines))
    findings = {}
    numeric = [(unit, int(unit['label'])) for unit in units if NUMERIC.match(unit['label'])]
    for (before, a), (after, b) in zip(numeric, numeric[1:]):
        if b <= a:
            problems.append(f'题号顺序不对：{a} 之后是 {b}')
        elif b > a + 1:
            missing = set(range(a + 1, b))
            merged = [lines[n]['id'] for n in before['lines']
                      if (match := ANCHOR.match(lines[n]['text'])) and int(match[1]) in missing]
            if merged:
                problems.append(f'题 {a} 的范围内出现题号行 {"、".join(merged)}，可能把相邻题合并了')
            else:
                note = f'题号 {a} 之后是 {b}（缺 {"、".join(map(str, sorted(missing)))}），须对照原卷确认原卷如此'
                findings.setdefault(before['label'], []).append(note)
                findings.setdefault(after['label'], []).append(note)
    for number, unit in enumerate(units, 1):
        unit['id'] = f'q{number:03d}'
        unit['findings'] = findings.get(unit['label'], [])
        above = [span for span in headers if span and unit['lines'] and span[-1] < unit['lines'][0]]
        if above:
            unit['context'] = ' '.join(lines[n]['text'].strip() for n in above[-1])[:300]
    plan = {'mode': 'crop', 'units': list(materials.values()) + list(option_sets.values()) + units,
            'paper_extra': outline.get('paper_extra') if isinstance(outline.get('paper_extra'), dict) else {},
            'notes': [note for note in outline.get('notes') or [] if isinstance(note, str) and note]}
    return plan, problems


MATERIAL_KINDS = ('passage', 'instructions', 'data', 'situation', 'option_description', 'listening_transcript', 'other')


def fallback_plan(outline, lines):
    """Whole-page mode for a paper whose outline failed twice.

    Question starts come from the outline when it named any, otherwise from
    printed question numbers. Shared materials are not separated in this mode;
    the extraction prompt says so and every unit gets a strong review.
    """
    index = {line['id']: line['n'] for line in lines}
    starts = {}
    for entry in (outline or {}).get('units') or []:
        if isinstance(entry, dict) and entry.get('start') in index and str(entry.get('label', '')).strip():
            starts.setdefault(index[entry['start']], str(entry['label']).strip())
    if not starts:
        expected = 1
        for line in lines:
            match = ANCHOR.match(line['text'])
            if match and int(match[1]) == expected:
                starts[line['n']] = match[1]
                expected += 1
    if not starts:
        return None
    answers = {}
    for entry in (outline or {}).get('answers') or []:
        span = _span(entry, index)
        if span is None:
            continue
        labels = entry.get('labels', [entry.get('label')])
        for label in labels if isinstance(labels, list) else [labels]:
            answers.setdefault(str(label), []).extend(span)
    answer_lines = {n for span in answers.values() for n in span}
    ordered = sorted(starts)
    units = []
    for number, start in enumerate(ordered, 1):
        source = lines[start]['source']
        end = ordered[number] if number < len(ordered) else len(lines)
        own = [n for n in range(start, end) if lines[n]['source'] == source and n not in answer_lines]
        units.append({'id': f'q{number:03d}', 'kind': 'question', 'label': starts[start], 'lines': own,
                      'answer_lines': sorted(set(answers.get(starts[start], []))), 'materials': [], 'findings': []})
    return {'mode': 'whole_page', 'units': units, 'paper_extra': {},
            'notes': ['结构大纲两次未通过覆盖检查，本卷按整页模式提取，共享材料未单独拆分，全部题目经强模型复核。']}


def regions(numbers, lines, figures, pages, mode):
    """Crop regions for a set of line numbers, in reading order.

    Consecutive items on the same page and column form one region, so a range
    running from the bottom of the left column to the top of the right column
    becomes two crops rather than one box spanning both columns.
    """
    wanted = set(numbers)
    items = [lines[n] for n in sorted(wanted)] + [f for f in figures if f['anchor'] in wanted]
    items.sort(key=lambda item: item['order'])
    runs = []
    for item in items:
        key = (item['source'], item['page']) if mode == 'whole_page' else (item['source'], item['page'], item['col'])
        if runs and runs[-1][0] == key:
            runs[-1][1].append(item)
        else:
            runs.append((key, [item]))
    result = []
    for key, members in runs:
        page = pages[key[:2]]
        width, height = page['size_px']
        if mode == 'whole_page':
            box = [0, 0, width, height]
        else:
            x0, x1 = page['extent'].get(key[2], (width, 0))
            box = [min([x0] + [m['bbox'][0] for m in members]) - PAD, min(m['bbox'][1] for m in members) - PAD,
                   max([x1] + [m['bbox'][2] for m in members]) + PAD, max(m['bbox'][3] for m in members) + PAD]
            box = [max(0, round(box[0])), max(0, round(box[1])), min(width, round(box[2])), min(height, round(box[3]))]
        result.append({'source': key[0], 'page': key[1], 'box': box, 'route': page['route'],
                       'lines': [m['id'] for m in members if m['kind'] == 'line'],
                       'figures': [m['id'] for m in members if m['kind'] != 'line']})
    return result


def build_units(plan, lines, figures, pages):
    """Attach regions, local text, figure candidates and answer data to each unit."""
    mode = plan['mode']
    by_id = {figure['id']: figure for figure in figures}
    for unit in plan['units']:
        unit['regions'] = regions(unit['lines'], lines, figures, pages, mode)
        unit['answer_regions'] = regions(unit.get('answer_lines', []), lines, figures, pages, mode)
        if mode == 'whole_page':
            # Whole pages are already in view; keep answer pages only when they add pages.
            shown = {(r['source'], r['page']) for r in unit['regions']}
            unit['answer_regions'] = [r for r in unit['answer_regions'] if (r['source'], r['page']) not in shown]
        unit['text'] = '\n'.join(lines[n]['text'] for n in unit['lines'])
        unit['answer_text'] = '\n'.join(lines[n]['text'] for n in unit.get('answer_lines', []))
        ids = [i for r in unit['regions'] + unit['answer_regions'] for i in r['figures']]
        if mode == 'whole_page':
            shown = {(r['source'], r['page']) for r in unit['regions'] + unit['answer_regions']}
            ids = [f['id'] for f in figures if (f['source'], f['page']) in shown]
        unit['candidates'] = [by_id[i] for i in dict.fromkeys(ids) if by_id[i]['kind'] == 'figure']
        unit['tables'] = any(by_id[i]['kind'] == 'table' for i in ids)
        unit['routes'] = sorted({r['route'] for r in unit['regions'] + unit['answer_regions']})
        unit['pages'] = sorted({r['page'] for r in unit['regions'] if r['source'] == 1})
        answer_sources = [lines[n]['source'] for n in unit.get('answer_lines', [])]
        if answer_sources:
            primary = sum(source == 1 for source in answer_sources)
            unit['answer_source'] = 'question_document' if primary * 2 > len(answer_sources) else 'answer_document'
    return plan['units']
