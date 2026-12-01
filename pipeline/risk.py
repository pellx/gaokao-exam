"""Risk score per unit and the review tier it earns. Standard library only.

The text-similarity term compares the model's text with the local text of the
same region. On a text-layer page that local text is exact, so a low ratio
means the model wrote something that is not on the page.
"""
import difflib
import hashlib
import re
import unicodedata
from dataclasses import dataclass

LATEX = re.compile(r'\\[A-Za-z]+|[{}$^_\\]')
SKIP_KEYS = {'id', 'type', 'source', 'asset', 'inline', 'needs_review', 'kind', 'pages', 'materials', 'option_set'}


@dataclass
class Policy:
    low: float = .3                # score below this: pass without review
    high: float = .7               # score at or above this: strong review
    min_review: str = 'none'       # none | light | strong
    sample_rate: float = .05       # share of low-risk passes audited by the strong model


def normalize(text):
    text = LATEX.sub('', unicodedata.normalize('NFKC', text))
    return ''.join(character for character in text.lower() if character.isalnum())


def flatten(value):
    """All human-readable text of a node, material or option list."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [text for item in value for text in flatten(item)]
    if isinstance(value, dict):
        return [text for key, item in value.items() if key not in SKIP_KEYS for text in flatten(item)]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [f'{value:g}']
    return []


def similarity(left, right):
    left, right = normalize(left), normalize(right)
    if not left and not right:
        return 1.0
    return difflib.SequenceMatcher(None, left, right, autojunk=False).ratio()


def sampled(entry_key, unit_id, rate):
    """Deterministic, so a rerun audits the same units and hits the cache."""
    value = int(hashlib.sha256(f'{entry_key}|{unit_id}'.encode()).hexdigest()[:8], 16) / 0x100000000
    return value < rate


def assess(unit, value, found, mode, policy):
    """Return (score, tier, reasons)."""
    reasons = []

    def add(points, reason):
        reasons.append(f'+{points:g} {reason}')
        return points

    model_text = ' '.join(flatten(value))
    local_text = unit['text'] + '\n' + unit.get('answer_text', '')
    score = 0.0
    if 'ocr' in unit['routes']:
        score += add(.25, '区域含 OCR 页')
    if len(normalize(local_text)) >= 20:
        ratio = similarity(model_text, local_text)
        if ratio < .5:
            score += add(.6, f'与本地文字相似度 {ratio:.2f}')
        elif ratio < .8:
            score += add(.3, f'与本地文字相似度 {ratio:.2f}')
        elif ratio < .92:
            score += add(.1, f'与本地文字相似度 {ratio:.2f}')
    else:
        score += add(.2, '本地文字过少，无法比对')
    if '$' in model_text:
        score += add(.1, '含公式')
    if unit.get('tables') or '"table"' in repr(value).replace("'", '"'):
        score += add(.15, '含表格')
    if unit.get('candidates') or unit.get('new_assets'):
        score += add(.1, '含配图')
    if unit.get('new_assets'):
        score += add(.3, '模型新建了配图裁剪')
    if found:
        score += add(.4 * min(len(found), 3), f'自动检查提示 {len(found)} 条')
    if mode == 'whole_page':
        score += add(1.0, '整页模式')
    tier = 'low' if score < policy.low else 'medium' if score < policy.high else 'high'
    if policy.min_review == 'strong' or (policy.min_review == 'light' and tier == 'low'):
        tier = 'high' if policy.min_review == 'strong' else 'medium'
        reasons.append(f'--min-review {policy.min_review}')
    return round(score, 3), tier, reasons
