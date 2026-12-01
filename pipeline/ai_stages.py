"""Model inputs and outputs for each stage of the direct-API pipeline.

The model has no tools. The controller hands it the OCR text, page images and
candidate figures, and receives one JSON object back. Everything a tool-using
agent used to do by hand - paths, SHA-256, the source block, the assets table,
cropping, file writes - is done here deterministically, so those are never
spent on tokens and can no longer be got wrong.
"""
import base64
import copy
import hashlib
import io
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

PAGE_SIDE = 1600
CROP_SIDE = 1024
REVIEW_PAGES = 4
NEW_ASSET_ID = re.compile(r'^ax[A-Za-z0-9_-]{1,40}$')
PAPER_EXTRAS = ('academic_year', 'exam_date')
VERDICTS = ('accept', 'reject', 'blocked')

RULES = """你是北京高考试卷结构化管线中的模型。你没有任何工具：不能读写文件、运行代码或联网。全部输入都在消息里，你只输出一个 JSON 对象，不要输出解释、前言或代码围栏。

忠实性规则：
- 只进行忠实提取。不解题、不补答案、不润色、不翻译、不更正原卷印刷字、不推测分值或难度；原卷没有的字段直接省略，不用 null 或空值。
- OCR 文本只是初稿，必须对照页图逐字核对。看不清或无法确定的字符不得猜测，在对应节点设置 "needs_review": true 并写 "notes"。
- 答案与题干的标点照原卷：原卷在“（x分）”前没有句号的不得补句号；原卷有句号、冒号、答空下划线的不得删改。
- 长材料、共用题干和共用选项只存一次并通过引用复用；大小问保持祖先链；公式转 LaTeX；表格用 table 对象逐格录入，表框位置不等于表格内容；不得用整页截图代替文字。
- 仅真实独立的答案附件算答案文件；题后答案的来源标为 question_document，答案附件中的答案标为 answer_document，禁止 inferred。

控制器负责的字段，你不要输出：format、paper、source、extraction.status、assets 表以及任何路径和 SHA-256。配图只通过资源 ID 引用，写成 {"asset": "<资源ID>"}。
"""

EXTRACT_CONTRACT = """输出一个 JSON 对象，只允许这些键：
- "questions"：按原卷顺序的顶层题目数组（必需），节点结构见规范。
- "materials"、"option_sets"：有才输出。
- "answer_sources"：属于独立答案附件的来源序号数组（序号从 1 起，来源 1 是主文件，不能列入）；没有就省略。
- "paper_extra"：原卷明确印出的 academic_year、exam_date；没有就省略。
- "new_assets"：只有候选配图缺失或裁剪不完整时才用，每项 {"id": "ax01", "source": 来源序号, "page": 页码, "box": [x0, y0, x1, y1]}，box 是该页宽高各按 0–1000 归一化的整数坐标，须包住完整坐标轴、图例和图中文字；id 以 ax 开头。
- "notes"：全卷级备注（如哪些页是答案、哪些页未提取及原因）。
- "needs_review"：全卷存在无法辨认或归属不确定的内容时为 true，此时必须有 notes。
逐页逐题提取全卷，保留原题号、最小小问、完整材料、选项、原答案、解析和原卷明确的分值；每个顶层题目写 pages。候选配图的 q_hint 只是定位提示，必须看图确认归属；广告、二维码和装饰图不要引用。"""

OPS_CONTRACT = """输出一个 JSON 对象：{"ops": [...], "new_assets": [...], "summary": "改了什么"}。new_assets 的格式与提取时相同，没有就省略。
ops 按顺序执行，节点用同级 id 组成的路径定位（如 "q012" 或 "q012/p1"）：
- {"op": "set", "node": "q012/p1", "field": "stem", "value": ...} 设置节点的一个字段
- {"op": "unset", "node": "q012/p1", "field": "score"} 删除节点的一个字段
- {"op": "replace_node", "node": "q012/p1", "value": {完整节点}}
- {"op": "insert_node", "after": "q012/p1", "value": {完整节点}}（也可用 "before"，或用 "parent": "q012" 追加到其 parts 末尾，"parent": "" 追加到顶层）
- {"op": "delete_node", "node": "q012/p1"}（只用于重复或误建的节点，禁止删题、删材料、删图或删答案来通过验收）
- {"op": "set_material", "id": "m001", "value": {...}}、{"op": "delete_material", "id": "m001"}
- {"op": "set_option_set", "id": "o001", "value": [...]}、{"op": "delete_option_set", "id": "o001"}
- {"op": "set_notes", "value": ["全卷备注", ...]}
只改必须改的内容，未涉及的部分不要动；不需要任何修改时 ops 为空数组。"""

REVIEW_CONTRACT = """输出一个 JSON 对象：{"verdict": "accept" | "reject" | "blocked", "issues": [...], "checked": "实际核对的页码、题目和配图范围"}。
issues 每项 {"source": 来源序号, "page": 页码, "node": "q012/p1 或 m001 或 资源ID", "field": "stem", "problem": "具体问题", "expected": "原卷内容"}。
本范围内没有任何问题才 accept；有任何与原卷不一致之处就 reject 并逐条列出；页图或配图无法辨认、缺失导致无法核对则 blocked。仅结构正确不等于 accept。"""

_SYSTEM = {}


def system_prompt(docs):
    """Identical for every call, so providers with prefix caching bill it once."""
    key = str(docs)
    if key not in _SYSTEM:
        guide = (Path(docs) / 'QUESTION_JSON_FORMAT.md').read_text(encoding='utf-8')
        schema = json.loads((Path(docs) / 'question-json-v1.schema.json').read_text(encoding='utf-8'))
        _SYSTEM[key] = (RULES + '\n# 数据规范\n\n' + guide + '\n\n# JSON Schema\n\n'
                        + json.dumps(schema, ensure_ascii=False, separators=(',', ':')))
    return _SYSTEM[key]


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def text_part(text):
    return {'type': 'text', 'text': text}


def image_part(path, side):
    """Downscaled JPEG data URL; the original file stays the audited source."""
    from PIL import Image
    with Image.open(path) as image:
        image = image.convert('RGB')
        image.thumbnail((side, side))
        buffer = io.BytesIO()
        image.save(buffer, 'JPEG', quality=85)
    return {'type': 'image_url',
            'image_url': {'url': 'data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')}}


def referenced_assets(value):
    found = set()
    if isinstance(value, dict):
        if isinstance(value.get('asset'), str):
            found.add(value['asset'])
        for nested in value.values():
            found |= referenced_assets(nested)
    elif isinstance(value, list):
        for nested in value:
            found |= referenced_assets(nested)
    return found


def source_index(task, name):
    return task['source_files'].index(name) + 1


def candidate_file(root, task, record):
    path = Path(root) / task['output_dir'] / record['path']
    return path if path.is_file() else Path(record['master_path'])


def task_summary(task, bundle=None):
    lines = [f"entry_key：{task['entry_key']}", '试卷元数据：' + compact(task['paper_metadata']), '来源文件：']
    for index, name in enumerate(task['source_files'], 1):
        pages = sum(page['source'] == name for page in bundle['pages']) if bundle else None
        lines.append(f"  来源 {index}：{Path(name).name}" + (f"（{pages} 页）" if pages else '')
                     + ('，主文件' if index == 1 else ''))
    return '\n'.join(lines)


def page_parts(root, task, bundle, pages, evidence):
    """OCR text, page image and that page's candidate figures, in reading order."""
    parts = []
    candidates = {record['id']: record for record in bundle.get('assets', [])}
    for page in pages:
        number = source_index(task, page['source'])
        notes = '；'.join(page.get('needs_review', []))
        parts.append(text_part(f"【来源 {number} 第 {page['page']} 页，文字来源 {page['route']}"
                               + (f"，注意：{notes}" if notes else '') + f"】\n{page['text']}"))
        image = Path(root) / page['image']
        parts.append(image_part(image, PAGE_SIDE))
        evidence.append({'kind': 'page', 'source': page['source'], 'page': page['page'], 'sha256': digest(image)})
        for table in page.get('table_candidates', []):
            parts.append(text_part(f"本页表格候选框（PDF 点，仅位置）：{table['bbox']}"))
        for asset_id in page.get('figure_candidates', []):
            record = candidates.get(asset_id)
            if record is None:
                continue
            crop = candidate_file(root, task, record)
            parts.append(text_part(f"候选配图 {asset_id}（来源 {number} 第 {page['page']} 页，"
                                   f"q_hint={record.get('q_hint')}，bbox={record['bbox']}）："))
            parts.append(image_part(crop, CROP_SIDE))
            evidence.append({'kind': 'candidate', 'id': asset_id, 'sha256': digest(crop)})
    return parts


def messages(docs, parts):
    return [{'role': 'system', 'content': system_prompt(docs)}, {'role': 'user', 'content': parts}]


def extraction_messages(root, docs, task, bundle):
    evidence = []
    parts = [text_part('任务：提取下面这份试卷的全部题目。\n' + task_summary(task, bundle)
                       + '\n以下按页给出本地 OCR 文本、原页图和候选配图。')]
    parts += page_parts(root, task, bundle, bundle['pages'], evidence)
    parts.append(text_part(EXTRACT_CONTRACT))
    return messages(docs, parts), evidence


def model_view(data):
    """What the model needs of paper.json: no paths, hashes or controller fields."""
    view = {key: data[key] for key in ('materials', 'option_sets', 'questions') if key in data}
    view['paper'] = data.get('paper', {})
    notes = data.get('extraction', {}).get('notes')
    if notes:
        view['notes'] = notes
    view['assets'] = {asset_id: {key: asset[key] for key in ('page',) if key in asset}
                      for asset_id, asset in data.get('assets', {}).items()}
    return view


def issue_pages(report):
    pages = set()
    for issue in report.get('issues', []):
        if isinstance(issue, dict) and isinstance(issue.get('page'), int):
            pages.add(issue['page'])
    return pages


def report_text(report):
    """Reviews by this pipeline carry issues; older reports only have free text."""
    if report.get('issues'):
        return compact(report['issues'])
    if report.get('errors'):
        return compact(report['errors'])
    return str(report.get('text', ''))[-8000:]


def repair_messages(root, docs, task, bundle, data, report, attempt):
    evidence = []
    wanted = issue_pages(report)
    pages = [page for page in bundle['pages'] if not wanted or page['page'] in wanted]
    scope = '报告涉及的页' if wanted else '全部页（报告未给出页码）'
    parts = [text_part(f'任务：第 {attempt} 次定点返修。独立复核否决了当前结果，只按复核报告逐项修复，'
                       '报告未提及的内容保持原样。若报告指出的是系统性问题（同一类标点、公式、表格或配图归属错误反复出现），'
                       '须在给出的页内排查并修复同类问题。\n' + task_summary(task, bundle)),
             text_part('当前 paper.json（控制器字段已省略）：\n' + compact(model_view(data))),
             text_part('独立复核报告：\n' + report_text(report)),
             text_part(f'下面给出{scope}的 OCR 文本、原页图和候选配图，修复必须以页图为准。')]
    parts += page_parts(root, task, bundle, pages, evidence)
    parts.append(text_part(OPS_CONTRACT))
    return messages(docs, parts), evidence


def fix_messages(docs, task, bundle, data, errors):
    candidates = [record['id'] for record in bundle.get('assets', [])] if bundle else []
    parts = [text_part('任务：只修校验错误。paper.json 已生成但控制器校验未通过。禁止重新提取，'
                       '禁止改动题目文字、答案和配图归属；只修复下列错误涉及的 Schema 字段、引用和同级 ID。\n'
                       + task_summary(task, bundle)),
             text_part('当前 paper.json（控制器字段已省略）：\n' + compact(model_view(data))),
             text_part('可引用的候选配图 ID：' + compact(candidates)),
             text_part('控制器校验错误：\n' + errors[:6000]),
             text_part(OPS_CONTRACT)]
    return messages(docs, parts)


def review_chunks(manifest, size=None):
    size = size or int(os.environ.get('GAOKAO_REVIEW_PAGES') or REVIEW_PAGES)
    return [manifest[start:start + size] for start in range(0, len(manifest), size)]


def review_messages(root, docs, task, data, chunk, position, total, previous=None):
    """One page range per call: the paper comes first so its tokens are cached
    across the ranges, and each call only has a few images to hold in view."""
    evidence = []
    out = Path(root) / task['output_dir']
    parts = [text_part('任务：独立只读复核。你与提取、返修不在同一会话，不得沿用其结论。\n' + task_summary(task)
                       + '\n待复核的 paper.json（控制器字段已省略）：\n' + compact(model_view(data)))]
    if previous:
        parts.append(text_part('历史复核报告（先验证其中属于本范围的问题确已修复，但仍须完整复核本范围）：\n'
                               + report_text(previous)))
    spans = '、'.join(f"来源 {source_index(task, page['source'])} 第 {page['page']} 页" for page in chunk)
    parts.append(text_part(f'本次是第 {position}/{total} 段，核对范围：{spans}。逐页把页图与 paper.json 中属于这些页的'
                           '题目、最小小问、选项、长材料、公式、表格、原答案和分值逐字对照；严查自编答案、改写和静默更正，'
                           '题干和答案末尾的句号、冒号、答空下划线须与原卷逐处一致。逐张核对下面给出的配图是否清晰、裁剪完整、'
                           '方向正确、归属正确，尤其坐标轴、化学式、图例和跨页文字。'))
    numbers = set()
    for page in chunk:
        image = Path(root) / page['image']
        parts.append(text_part(f"【来源 {source_index(task, page['source'])} 第 {page['page']} 页 原页图】"))
        parts.append(image_part(image, PAGE_SIDE))
        evidence.append({'kind': 'page', 'source': page['source'], 'page': page['page'], 'sha256': digest(image)})
        numbers.add(page['page'])
    for asset_id, asset in sorted(data.get('assets', {}).items()):
        # Assets without a page cannot be placed, so every range checks them.
        if asset.get('kind', 'image') != 'image' or ('page' in asset and asset['page'] not in numbers):
            continue
        parts.append(text_part(f"配图 {asset_id}（第 {asset.get('page', '?')} 页）："))
        parts.append(image_part(out / asset['path'], CROP_SIDE))
        evidence.append({'kind': 'asset', 'id': asset_id, 'sha256': digest(out / asset['path'])})
    if position == total:
        parts.append(text_part('这是最后一段，另须做全卷检查：题号是否有缺漏或重复，每个叶子是否能沿祖先链得到完整上下文，'
                               '材料和共用选项是否只存一次且引用正确，是否有题目未标 pages 而可能逃过分段核对。'))
    parts.append(text_part(REVIEW_CONTRACT))
    return messages(docs, parts), evidence


def review_result(value):
    verdict = str(value.get('verdict', '')).strip().lower()
    issues = [issue for issue in value.get('issues', []) if isinstance(issue, dict)] \
        if isinstance(value.get('issues'), list) else []
    if verdict not in VERDICTS:
        verdict = 'unknown'
    # An acceptance that lists problems is contradictory and can never verify.
    if verdict == 'accept' and issues:
        verdict = 'unknown'
    return verdict, issues


def merge_reviews(results):
    """Every range must accept; anything unclear is never read as acceptance."""
    verdicts = [verdict for verdict, _ in results]
    issues = [issue for _, found in results for issue in found]
    if 'blocked' in verdicts:
        return 'blocked', issues
    if 'unknown' in verdicts:
        return 'unknown', issues
    if 'reject' in verdicts:
        return 'reject', issues
    return ('accept', issues) if verdicts else ('unknown', issues)


def find_node(data, path):
    nodes = data.setdefault('questions', [])
    parts = [part for part in str(path).split('/') if part]
    if not parts:
        raise ValueError('Empty node path')
    for depth, node_id in enumerate(parts):
        index = next((i for i, node in enumerate(nodes) if isinstance(node, dict) and node.get('id') == node_id), None)
        if index is None:
            raise ValueError(f'Node not found: {path}')
        if depth == len(parts) - 1:
            return nodes, index
        nodes = nodes[index].get('parts')
        if not isinstance(nodes, list):
            raise ValueError(f'Node has no parts: {"/".join(parts[:depth + 1])}')
    raise ValueError(f'Node not found: {path}')


def apply_ops(data, ops):
    """Apply edits to a copy; any invalid operation rejects the whole batch."""
    if not isinstance(ops, list):
        raise ValueError('ops must be an array')
    data = copy.deepcopy(data)
    for number, operation in enumerate(ops, 1):
        try:
            kind = operation['op']
            if kind in ('set', 'unset'):
                nodes, index = find_node(data, operation['node'])
                if kind == 'set':
                    nodes[index][operation['field']] = operation['value']
                else:
                    nodes[index].pop(operation['field'], None)
            elif kind == 'replace_node':
                nodes, index = find_node(data, operation['node'])
                if not isinstance(operation['value'], dict):
                    raise ValueError('value must be a node object')
                nodes[index] = operation['value']
            elif kind == 'delete_node':
                nodes, index = find_node(data, operation['node'])
                del nodes[index]
            elif kind == 'insert_node':
                if not isinstance(operation['value'], dict):
                    raise ValueError('value must be a node object')
                if 'after' in operation or 'before' in operation:
                    nodes, index = find_node(data, operation.get('after', operation.get('before')))
                    nodes.insert(index + ('after' in operation), operation['value'])
                elif operation['parent']:
                    nodes, index = find_node(data, operation['parent'])
                    nodes[index].setdefault('parts', []).append(operation['value'])
                else:
                    data.setdefault('questions', []).append(operation['value'])
            elif kind in ('set_material', 'set_option_set'):
                data.setdefault('materials' if kind == 'set_material' else 'option_sets', {})[operation['id']] = \
                    operation['value']
            elif kind in ('delete_material', 'delete_option_set'):
                data.get('materials' if kind == 'delete_material' else 'option_sets', {}).pop(operation['id'], None)
            elif kind == 'set_notes':
                if operation['value']:
                    data['extraction']['notes'] = operation['value']
                else:
                    data['extraction'].pop('notes', None)
            else:
                raise ValueError(f'Unknown op: {kind}')
        except (KeyError, TypeError) as error:
            raise ValueError(f'Operation {number} is malformed: {error!r}') from error
        except ValueError as error:
            raise ValueError(f'Operation {number}: {error}') from error
    for name in ('materials', 'option_sets'):
        if not data.get(name):
            data.pop(name, None)
    return data


def crop_new_asset(root, task, bundle, spec):
    """Cut a model-requested figure from the audited page render."""
    from PIL import Image
    asset_id = spec.get('id')
    box = spec.get('box')
    if not isinstance(asset_id, str) or not NEW_ASSET_ID.match(asset_id):
        raise ValueError(f'new_assets id must start with ax: {asset_id!r}')
    if (not isinstance(box, list) or len(box) != 4 or not all(isinstance(v, (int, float)) for v in box)
            or not (0 <= box[0] < box[2] <= 1000 and 0 <= box[1] < box[3] <= 1000)):
        raise ValueError(f'new_assets box must be [x0,y0,x1,y1] within 0-1000: {asset_id}')
    sources = task['source_files']
    if not isinstance(spec.get('source'), int) or not 1 <= spec['source'] <= len(sources):
        raise ValueError(f'new_assets source is not a source index: {asset_id}')
    page = next((p for p in bundle['pages']
                 if p['source'] == sources[spec['source'] - 1] and p['page'] == spec.get('page')), None)
    if page is None:
        raise ValueError(f'new_assets page does not exist: {asset_id}')
    destination = Path(root) / task['output_dir'] / 'assets' / f'{asset_id}.png'
    destination.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(Path(root) / page['image']) as image:
        width, height = image.size
        image.crop((round(box[0] * width / 1000), round(box[1] * height / 1000),
                    round(box[2] * width / 1000), round(box[3] * height / 1000))).save(destination)
    points = page['page_size_pt']
    return asset_id, {'path': f'assets/{asset_id}.png', 'kind': 'image', 'page': page['page'],
                      'bbox': [round(box[0] * points[0] / 1000, 3), round(box[1] * points[1] / 1000, 3),
                               round(box[2] * points[0] / 1000, 3), round(box[3] * points[1] / 1000, 3)],
                      'sha256': digest(destination)}


def rebuild_assets(root, task, bundle, data, new_assets=None):
    """The assets table is derived from what the content references.

    Existing entries win, so figures a previous pass fixed by hand are kept;
    otherwise the entry comes from the local candidate with that ID.
    """
    out = Path(root) / task['output_dir']
    made = {}
    for spec in new_assets or []:
        if not isinstance(spec, dict):
            raise ValueError('new_assets items must be objects')
        asset_id, entry = crop_new_asset(root, task, bundle, spec)
        made[asset_id] = entry
    existing = data.get('assets', {})
    candidates = {record['id']: record for record in bundle.get('assets', [])} if bundle else {}
    content = {key: value for key, value in data.items() if key != 'assets'}
    assets = {}
    for asset_id in sorted(referenced_assets(content)):
        if asset_id in made:
            assets[asset_id] = made[asset_id]
        elif asset_id in existing:
            assets[asset_id] = existing[asset_id]
        elif asset_id in candidates:
            record = candidates[asset_id]
            destination = out / record['path']
            if not destination.is_file():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(record['master_path'], destination)
            assets[asset_id] = {'path': record['path'], 'kind': 'image', 'page': record['page'],
                                'bbox': record['bbox'], 'sha256': digest(destination)}
        # Anything else stays undefined and is reported by validation.
    if assets:
        data['assets'] = assets
    else:
        data.pop('assets', None)
    return data


def assemble(root, task, bundle, body, model):
    """Wrap the model's content in every field the controller is responsible for."""
    if not isinstance(body.get('questions'), list):
        raise ValueError('Model output has no questions array')
    out = Path(root) / task['output_dir']
    sources = task['source_files']
    primary = sources[0]
    relative = lambda name: os.path.relpath(Path(root) / name, out).replace('\\', '/')
    paper = {key: value for key, value in (body.get('paper_extra') or {}).items()
             if key in PAPER_EXTRAS and isinstance(value, str) and value}
    paper.update(task['paper_metadata'])
    source = {'file': relative(primary), 'sha256': task['source_hashes'][primary],
              'page_count': sum(page['source'] == primary for page in bundle['pages'])}
    answers = [sources[index - 1] for index in body.get('answer_sources') or []
               if isinstance(index, int) and 2 <= index <= len(sources)]
    if answers:
        source['answer_files'] = [{'file': relative(name), 'sha256': task['source_hashes'][name]}
                                  for name in dict.fromkeys(answers)]
    notes = [note for note in body.get('notes') or [] if isinstance(note, str) and note]
    extraction = {'status': 'needs_review' if body.get('needs_review') and notes else 'draft',
                  'tool': f'local-hybrid-v1（PP-OCRv5 + DocLayout-YOLO）+ 直接 API {model}',
                  'created_at': datetime.now(timezone.utc).isoformat()}
    if notes:
        extraction['notes'] = notes
    data = {'format': 'exam-questions/v1', 'paper': paper, 'source': source, 'extraction': extraction}
    for name in ('materials', 'option_sets'):
        if isinstance(body.get(name), dict) and body[name]:
            data[name] = body[name]
    data['questions'] = body['questions']
    return rebuild_assets(root, task, bundle, data, body.get('new_assets'))


def write_paper(root, task, data):
    path = Path(root) / task['output_dir'] / 'paper.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)
    return path
