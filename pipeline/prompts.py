"""Every message sent to a model, plus the JSON schemas for structured output.

Messages are built as specs: images are {'type': 'image', 'path', 'sha256',
'side'} and only become base64 data URLs in the gateway on a cache miss, so a
cache key is computed from image hashes rather than megabytes of payload.
The system prefix is identical in every call so provider prefix caching applies.
"""
import json
from pathlib import Path

PROMPT_VERSION = 'v2.1'
PAGE_SIDE, REGION_SIDE, FIGURE_SIDE = 1280, 1600, 1024

RULES = """你是北京高考试卷结构化管线中的模型。你没有任何工具：不能读写文件、运行代码或联网。全部输入都在消息里，你只输出一个 JSON 对象，不要输出解释、前言或代码围栏。

忠实性规则：
- 只进行忠实提取。不解题、不补答案、不润色、不翻译、不更正原卷印刷字、不推测分值或难度；原卷没有的字段直接省略，不用 null 或空值。
- 本地文字（文本层或 OCR）只是初稿，必须对照图片逐字核对。看不清或无法确定的字符不得猜测，在对应节点设置 "needs_review": true 并写 "notes"。
- 答案与题干的标点照原卷：原卷在“（x分）”前没有句号的不得补句号；原卷有句号、冒号、答空下划线的不得删改。
- 公式转 LaTeX（行内 $...$，独立 $$...$$）；表格用 table 对象逐格录入，表格候选框只是位置，不等于表格内容；不得用整页截图代替文字。
- 答案只能来自给出的原卷或答案文件区域，来源按消息中给定的值填写，禁止 inferred；没有答案区域就不写 answer 和 analysis。
- 长材料、共用题干和共用选项只存一次：只能通过消息中给出的材料 ID、共用选项 ID 引用，不要把它们抄进题干。
- 配图只通过资源 ID 引用，写成 {"asset": "<ID>"}，只能使用消息中给出的候选配图 ID 或你在 new_assets 中新建的 ID；广告、二维码和装饰图不要引用。

程序负责的字段，你不要输出或不必在意：format、paper、source、extraction、assets 表、路径、SHA-256、顶层题目的 id 与 pages。节点上的 needs_review / notes 照常输出，程序会把它们移到处理记录 log.json 中。
"""

NEW_ASSETS = """"new_assets"：仅当候选配图缺失或裁剪不完整时使用，每项 {"id": "ax1", "region": 区域序号（答案区域接着区域编号）, "box": [x0, y0, x1, y1]}，box 是该区域图片宽高各按 0–1000 归一化的整数坐标，须包住完整坐标轴、图例和图中文字；id 以 ax 开头，在内容中用 {"asset": "ax1"} 引用。"""

OUTLINE_CONTRACT = """输出一个 JSON 对象，只给结构，不要抄写题目内容。所有范围都用起止行号（含两端）表示：
- "units"：按原卷顺序的顶层题目，每项 {"label": "原题号", "start": "L..", "end": "L..", "materials": ["m1"], "option_set": "o1"}。一个顶层题目连同全部小问、选项和图注是一个单元，不含答案解析；materials、option_set 没有就省略。
- "materials"：多题共用的文章或材料，每项 {"id": "m1", "kind": "passage|instructions|data|situation|option_description|listening_transcript|other", "start", "end"}。
- "option_sets"：多题共用的一组选项（如七选五），每项 {"id": "o1", "start", "end"}。
- "answers"：答案、解析、评分标准的范围，每项 {"labels": ["1"], "start", "end"}；一行答案表含多道题时 labels 列出全部题号。
- "headers"：试卷标题、注意事项、大题说明（如“一、选择题（每题3分）”）。
- "non_content"：广告、二维码说明、水印碎片、页眉页脚、页码、封面等，每项 {"start", "end", "reason"}；水印碎片可以落在题目范围内部。
- "paper_extra"：原卷明确印出的 academic_year（如 "2025-2026"）、exam_date；没有就省略。
- "notes"：全卷备注（如哪些页是答案、哪些页不是试题）。
除 non_content 外，每个有文字的行必须恰好属于一个范围，范围之间不得重叠。"""

QUESTION_CONTRACT = """输出一个 JSON 对象：
- "question"：本题的完整节点（必需），按规范保留原题号 label、全部小问 parts（小问 id 用 p1、p2…，同级唯一）、选项、原答案、解析和原卷明确的分值。
- """ + NEW_ASSETS + """没有就省略。"""

MATERIAL_CONTRACT = """输出一个 JSON 对象：
- "material"：{"kind": 给定的类型, "title": 原标题（没有就省略）, "content": 完整材料内容}。
- """ + NEW_ASSETS + """没有就省略。"""

OPTION_SET_CONTRACT = """输出一个 JSON 对象：
- "options"：按原卷顺序的共用选项数组，每项 {"key": "A", "content": ...}。
- """ + NEW_ASSETS + """没有就省略。"""

REVIEW_CONTRACT = """输出一个 JSON 对象：{"verdict": "accept" | "reject" | "blocked", "issues": [...], "ops": [...]}，需要补图时另加 new_assets（格式同提取）。
- 与原卷完全一致才 accept，此时 issues 和 ops 都为空数组；仅结构正确不等于 accept。
- 有任何不一致就 reject：issues 每项 {"path": "p1", "field": "stem", "problem": "具体问题", "expected": "原卷内容"}，并在 ops 中给出改正后的值。
- 图片无法辨认、缺失，导致无法确定正确内容时 blocked。
ops 按顺序执行，path 是本单元内的节点路径（"" 表示本单元根节点，"p1/p2" 表示第一层 p1 下的 p2）：
- {"op": "set", "path": "p1", "field": "stem", "value": ...} 设置一个字段
- {"op": "unset", "path": "p1", "field": "score"} 删除一个字段
- {"op": "replace", "path": "p1", "value": {完整节点}} 整体替换（增删小问时替换其父节点）
共用选项单元的根是选项数组，只能用 {"op": "replace", "path": "", "value": [...]}。只改必须改的内容。"""

_SYSTEM = {}


def system_prompt(docs):
    key = str(docs)
    if key not in _SYSTEM:
        guide = (Path(docs) / 'QUESTION_JSON_FORMAT.md').read_text(encoding='utf-8')
        schema = json.loads((Path(docs) / 'question-json-v1.schema.json').read_text(encoding='utf-8'))
        _SYSTEM[key] = (RULES + '\n# 数据规范\n\n' + guide + '\n\n# 节点 JSON Schema（内存表示，含 needs_review/notes）\n\n'
                        + json.dumps(schema['$defs'], ensure_ascii=False, separators=(',', ':')))
    return _SYSTEM[key]


def text(value):
    return {'type': 'text', 'text': value}


def image(path, sha256, side):
    return {'type': 'image', 'path': str(path), 'sha256': sha256, 'side': side}


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def messages(docs, parts):
    return [{'role': 'system', 'content': system_prompt(docs)}, {'role': 'user', 'content': parts}]


def paper_summary(task, bundle):
    lines = [f"entry_key：{task['entry_key']}", '试卷元数据：' + compact(task['paper_metadata']), '来源文件：']
    for index, name in enumerate(task['source_files'], 1):
        pages = sum(page['source'] == index for page in bundle['pages'])
        lines.append(f'  来源 {index}：{Path(name).name}（{pages} 页）' + ('，主文件' if index == 1 else ''))
    return '\n'.join(lines)


def numbered(line, page):
    width, height = page['size_px']
    x0, y0, x1, y1 = line['bbox']
    box = ','.join(str(round(v)) for v in (x0 * 1000 / width, y0 * 1000 / height, x1 * 1000 / width, y1 * 1000 / height))
    return f"{line['id']} [{line['source']}-{line['page']} {box}] {line['text']}"


def outline_messages(docs, task, bundle, lines, pages, problems=None):
    parts = [text('任务：给出这份试卷的结构大纲。\n' + paper_summary(task, bundle)
                  + '\n下面按阅读顺序列出全部文字行，格式为“行号 [来源-页 x0,y0,x1,y1] 文字”，坐标是该页宽高归一化到 0–1000 的值；'
                    '双栏页已按先左栏后右栏排好。只用行号引用位置。')]
    parts.append(text('\n'.join(numbered(line, pages[(line['source'], line['page'])]) for line in lines)))
    for (source, number), page in sorted(pages.items()):
        parts.append(text(f'【来源 {source} 第 {number} 页】'))
        parts.append(image(page['image'], page['image_sha256'], PAGE_SIDE))
    if problems:
        parts.append(text('上一次给出的大纲未通过程序检查，请修正后重新输出完整大纲：\n- ' + '\n- '.join(problems)))
    parts.append(text(OUTLINE_CONTRACT))
    return messages(docs, parts)


def _region_parts(title, regions, start=1):
    parts = []
    for number, region in enumerate(regions, start):
        parts.append(text(f'{title} {number}（来源 {region["source"]} 第 {region["page"]} 页）：'))
        parts.append(image(region['crop'], region['sha256'], REGION_SIDE))
    return parts


def unit_parts(unit, plan):
    """Everything the model sees about one unit: crops, local text, candidates, references."""
    kind = {'question': f'第 {unit.get("label")} 题', 'material': '共用材料', 'option_set': '共用选项'}[unit['kind']]
    head = [f'单元 {unit["id"]}：{kind}。']
    if plan.get('mode') == 'whole_page':
        head.append('本卷为整页模式：图片是整页，只提取本单元的内容，其余题目不要输出。'
                    '若本题依赖的共享材料不属于本题，不要抄写，在根节点设置 needs_review 并在 notes 说明。')
    if unit.get('scope'):
        head.append(unit['scope'])          # set only by the review of existing results (review.py)
    if unit.get('context'):
        head.append(f'所在部分的说明：{unit["context"]}')
    if unit['kind'] == 'material':
        head.append(f'材料类型：{unit["material_kind"]}')
    head.append(f'本地文字（路由 {"/".join(unit["routes"]) or "无"}，仅供参考，以图片为准）：\n{unit["text"] or "（无）"}')
    parts = [text('\n'.join(head))]
    parts += _region_parts('区域', unit['regions'])
    if unit.get('answer_regions'):
        parts.append(text(f'本题的答案/解析区域，answer.source 写 "{unit["answer_source"]}"。本地文字：\n{unit["answer_text"]}'))
        parts += _region_parts('答案区域', unit['answer_regions'], len(unit['regions']) + 1)
    for candidate in unit['candidates']:
        parts.append(text(f'候选配图 {candidate["id"]}（来源 {candidate["source"]} 第 {candidate["page"]} 页）：'))
        parts.append(image(candidate['crop'], candidate['sha256'], FIGURE_SIDE))
    for extra in unit.get('new_assets', []):
        parts.append(text(f'已新建配图 {extra["id"]}：'))
        parts.append(image(extra['crop'], extra['sha256'], FIGURE_SIDE))
    references = []
    by_id = {other['id']: other for other in plan['units']}
    for material_id in unit.get('materials', []):
        material = by_id.get(material_id, {})
        first = (material.get('text') or '').split('\n', 1)[0][:60]
        references.append(f'材料 {material_id}（{material.get("material_kind")}，首行：{first}）')
    if unit.get('option_set'):
        references.append(f'共用选项 {unit["option_set"]}（本题不写 options，写 "option_set": "{unit["option_set"]}"）')
    if references:
        parts.append(text('本题可引用：' + '；'.join(references)))
    return parts


CONTRACTS = {'question': QUESTION_CONTRACT, 'material': MATERIAL_CONTRACT, 'option_set': OPTION_SET_CONTRACT}


def extract_messages(docs, task, bundle, unit, plan, errors=None):
    parts = [text('任务：提取一个单元。\n' + paper_summary(task, bundle))] + unit_parts(unit, plan)
    if errors:
        parts.append(text('上一次输出未通过程序检查，请修正后重新输出完整结果：\n- ' + '\n- '.join(errors)))
    parts.append(text(CONTRACTS[unit['kind']]))
    return messages(docs, parts)


def review_messages(docs, task, bundle, unit, plan, value, findings, tier, history=None):
    depth = '逐字逐符号' if tier == 'strong' else '逐项'
    parts = [text(f'任务：独立复核一个单元（{depth}核对）。你与提取不在同一会话，不得沿用其结论。\n' + paper_summary(task, bundle))]
    parts += unit_parts(unit, plan)
    parts.append(text('待复核的 JSON：\n' + compact(value)))
    if findings:
        parts.append(text('程序自动检查提示（须对照原卷确认，原卷确实如此就不必改）：\n- ' + '\n- '.join(findings)))
    if history:
        parts.append(text('之前的复核与返修记录（先确认这些问题确已修好，再完整复核）：\n' + compact(history)))
    parts.append(text('把图片与 JSON 逐项对照：题干、小问、选项、公式、表格、答案、解析、分值和配图归属；严查自编答案、改写和静默更正，'
                      '句末标点和答空下划线须与原卷一致。'))
    parts.append(text(REVIEW_CONTRACT))
    return messages(docs, parts)


def response_schemas(docs):
    """JSON schemas for response_format (GAOKAO_STRUCTURED=1); always re-checked locally."""
    defs = json.loads((Path(docs) / 'question-json-v1.schema.json').read_text(encoding='utf-8'))['$defs']
    span = {'type': 'object', 'required': ['start', 'end'],
            'properties': {'start': {'type': 'string'}, 'end': {'type': 'string'}}}
    new_assets = {'type': 'array', 'items': {'type': 'object', 'required': ['id', 'region', 'box'], 'properties': {
        'id': {'type': 'string'}, 'region': {'type': 'integer'},
        'box': {'type': 'array', 'items': {'type': 'number'}, 'minItems': 4, 'maxItems': 4}}}}

    def wrap(name, properties, required):
        return {'type': 'json_schema', 'json_schema': {'name': name, 'strict': False, 'schema': {
            'type': 'object', 'properties': properties, 'required': required, '$defs': defs}}}

    ranges = {'type': 'array', 'items': span}
    return {
        'outline': wrap('outline', {'units': ranges, 'materials': ranges, 'option_sets': ranges, 'answers': ranges,
                                    'headers': ranges, 'non_content': ranges, 'paper_extra': {'type': 'object'},
                                    'notes': {'type': 'array', 'items': {'type': 'string'}}}, ['units']),
        'question': wrap('question', {'question': {'$ref': '#/$defs/question'}, 'new_assets': new_assets}, ['question']),
        'material': wrap('material', {'material': {'$ref': '#/$defs/material'}, 'new_assets': new_assets}, ['material']),
        'option_set': wrap('option_set', {'options': {'type': 'array', 'items': {'$ref': '#/$defs/option'}},
                                          'new_assets': new_assets}, ['options']),
        'review': wrap('review', {'verdict': {'enum': ['accept', 'reject', 'blocked']},
                                  'issues': {'type': 'array', 'items': {'type': 'object'}},
                                  'ops': {'type': 'array', 'items': {'type': 'object'}}, 'new_assets': new_assets},
                       ['verdict', 'issues', 'ops']),
    }
