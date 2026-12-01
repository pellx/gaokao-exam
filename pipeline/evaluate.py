"""Field-level agreement between a pipeline result and an already-verified paper.

Standard library only. Both sides are v1-shaped dicts from paper_io.load, so
v1 and v2 directories compare the same way. Questions are matched by printed
label, assets by page and box overlap (their ids differ between runs).
"""
from risk import flatten, similarity

FIELDS = ('stem', 'options', 'answer', 'analysis')


def field_text(node, field):
    texts = flatten(node.get(field)) if field in node else []
    for part in node.get('parts') or []:
        texts.append(field_text(part, field))
    return ' '.join(t for t in texts if t)


def asset_boxes(node, assets):
    found = []

    def visit(value):
        if isinstance(value, dict):
            if isinstance(value.get('asset'), str) and value['asset'] in assets:
                found.append(assets[value['asset']])
            for nested in value.values():
                visit(nested)
        elif isinstance(value, list):
            for nested in value:
                visit(nested)

    visit(node)
    return found


def overlap(a, b):
    if a.get('page') != b.get('page') or 'bbox' not in a or 'bbox' not in b:
        return 0.0
    (ax0, ay0, ax1, ay1), (bx0, by0, bx1, by1) = a['bbox'], b['bbox']
    inter = max(0, min(ax1, bx1) - max(ax0, bx0)) * max(0, min(ay1, by1) - max(ay0, by0))
    union = (ax1 - ax0) * (ay1 - ay0) + (bx1 - bx0) * (by1 - by0) - inter
    return inter / union if union > 0 else 0.0


def compare(reference, candidate):
    ref = {q['label']: q for q in reference.get('questions', [])}
    got = {q['label']: q for q in candidate.get('questions', [])}
    rows = []
    for label, node in ref.items():
        if label not in got:
            continue
        row = {'label': label}
        for field in FIELDS:
            left, right = field_text(node, field), field_text(got[label], field)
            row[field] = round(similarity(left, right), 4) if left or right else None
        expected = asset_boxes(node, reference.get('assets', {}))
        actual = asset_boxes(got[label], candidate.get('assets', {}))
        matched = sum(any(overlap(e, a) >= .5 for a in actual) for e in expected)
        row['assets'] = {'expected': len(expected), 'matched': matched, 'extra': max(0, len(actual) - matched)}
        rows.append(row)
    summary = {'questions': len(ref), 'matched': len(rows),
               'missing': [label for label in ref if label not in got],
               'extra': [label for label in got if label not in ref]}
    for field in FIELDS:
        values = [row[field] for row in rows if row[field] is not None]
        summary[field] = round(sum(values) / len(values), 4) if values else None
    expected = sum(row['assets']['expected'] for row in rows)
    summary['asset_attribution'] = round(sum(row['assets']['matched'] for row in rows) / expected, 4) if expected else None
    summary['materials'] = round(similarity(' '.join(flatten(reference.get('materials', {}))),
                                            ' '.join(flatten(candidate.get('materials', {})))), 4)
    return {'summary': summary, 'questions': rows}
