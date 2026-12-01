"""Local checks on model output, program-owned fields, edit ops and assembly.

Standard library only. Unit output is validated here without jsonschema, using
the field lists read from the v1 schema file, so the model is checked even
when structured output is off; the full schema runs again on the written files.
"""
import copy
import hashlib
import json
import os
import re
from pathlib import Path

ID = re.compile(r'^[A-Za-z0-9_-]+$')
QUESTION_ORDER = ('id', 'label', 'type', 'type_original', 'stem', 'materials', 'options', 'option_set', 'answer',
                  'analysis', 'score', 'pages', 'parts', 'needs_review', 'notes', 'extensions')
_SHAPE = {}


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def shape(docs):
    """Allowed keys and enums, read from the schema so they cannot drift from it."""
    key = str(docs)
    if key not in _SHAPE:
        defs = json.loads((Path(docs) / 'question-json-v1.schema.json').read_text(encoding='utf-8'))['$defs']
        _SHAPE[key] = {
            'question': set(defs['question']['properties']),
            'types': set(defs['question']['properties']['type']['enum']),
            'material': set(defs['material']['properties']),
            'material_kinds': set(defs['material']['properties']['kind']['enum']),
            'answer': set(defs['answer']['properties']),
            'sources': set(defs['answer']['properties']['source']['enum']),
        }
    return _SHAPE[key]


def content_errors(value, where, context, errors):
    if isinstance(value, str):
        if not value:
            errors.append(f'{where}: 空字符串')
        return
    if not isinstance(value, list) or not value:
        errors.append(f'{where}: 内容必须是非空字符串或非空数组')
        return
    for position, block in enumerate(value):
        at = f'{where}[{position}]'
        if isinstance(block, str):
            if not block:
                errors.append(f'{at}: 空字符串')
        elif isinstance(block, dict) and 'asset' in block:
            if set(block) - {'asset', 'caption', 'inline'}:
                errors.append(f'{at}: 图片块只允许 asset/caption/inline')
            if block['asset'] not in context['assets']:
                errors.append(f'{at}: 未提供的配图 ID {block["asset"]!r}')
        elif isinstance(block, dict) and set(block) == {'table'} and isinstance(block['table'], dict):
            table = block['table']
            if set(table) - {'caption', 'header', 'rows'} or not isinstance(table.get('rows'), list) or not table['rows']:
                errors.append(f'{at}: 表格必须有非空 rows，且只允许 caption/header/rows')
                continue
            for cell_at, cell in [(f'{at}.header[{i}]', c) for i, c in enumerate(table.get('header') or [])] + [
                    (f'{at}.rows[{r}][{c}]', cell) for r, row in enumerate(table['rows'])
                    for c, cell in enumerate(row if isinstance(row, list) and row else [None])]:
                content_errors(cell, cell_at, context, errors)
        else:
            errors.append(f'{at}: 不是文字、图片块或表格')


def node_errors(node, where, context, errors):
    allowed = context['shape']
    if not isinstance(node, dict):
        errors.append(f'{where}: 节点必须是对象')
        return
    for key in sorted(set(node) - allowed['question']):
        errors.append(f'{where}: 不允许的字段 {key}')
    for key in ('id', 'label', 'type'):
        if not isinstance(node.get(key), str) or not node.get(key):
            errors.append(f'{where}: 缺少 {key}')
    if isinstance(node.get('id'), str) and not ID.match(node['id']):
        errors.append(f'{where}: id 只能含字母、数字、_、-')
    if node.get('type') not in allowed['types']:
        errors.append(f'{where}: type 不是标准值：{node.get("type")!r}')
    if ('parts' in node) != (node.get('type') == 'composite'):
        errors.append(f'{where}: 有 parts 的节点必须且只能是 composite')
    if 'options' in node and 'option_set' in node:
        errors.append(f'{where}: 同一节点不能同时有 options 和 option_set')
    for field in ('stem', 'analysis'):
        if field in node:
            content_errors(node[field], f'{where}.{field}', context, errors)
    if 'options' in node:
        if not isinstance(node['options'], list) or not node['options']:
            errors.append(f'{where}.options: 必须是非空数组')
        else:
            for position, option in enumerate(node['options']):
                option_errors(option, f'{where}.options[{position}]', context, errors)
    if 'option_set' in node and node['option_set'] not in context['option_sets']:
        errors.append(f'{where}: 未提供的共用选项 {node["option_set"]!r}')
    materials = node.get('materials', [])
    if 'materials' in node and (not isinstance(materials, list) or not materials or len(set(materials)) != len(materials)):
        errors.append(f'{where}.materials: 必须是不重复的非空数组')
    for material_id in materials if isinstance(materials, list) else []:
        if material_id not in context['materials']:
            errors.append(f'{where}: 未提供的材料 {material_id!r}')
    if 'answer' in node:
        answer = node['answer']
        if not isinstance(answer, dict) or answer.get('source') not in allowed['sources']:
            errors.append(f'{where}.answer: 必须是对象且 source 合法')
        else:
            if answer['source'] == 'inferred':
                errors.append(f'{where}.answer: 禁止 inferred')
            if set(answer) - allowed['answer']:
                errors.append(f'{where}.answer: 不允许的字段 {sorted(set(answer) - allowed["answer"])}')
            if not set(answer) & {'choices', 'content', 'pairs', 'rubric'}:
                errors.append(f'{where}.answer: 需要 choices/content/pairs/rubric 之一')
            if 'choices' in answer and (not isinstance(answer['choices'], list) or not answer['choices']
                                        or not all(isinstance(c, str) and c for c in answer['choices'])):
                errors.append(f'{where}.answer.choices: 必须是非空字符串数组')
            if 'content' in answer:
                content_errors(answer['content'], f'{where}.answer.content', context, errors)
            for position, item in enumerate(answer.get('rubric') or []):
                if not isinstance(item, dict) or 'content' not in item:
                    errors.append(f'{where}.answer.rubric[{position}]: 需要 content')
                else:
                    content_errors(item['content'], f'{where}.answer.rubric[{position}].content', context, errors)
    if 'score' in node and (isinstance(node['score'], bool) or not isinstance(node['score'], (int, float))
                            or node['score'] < 0):
        errors.append(f'{where}.score: 必须是非负数')
    if 'pages' in node and (not isinstance(node['pages'], list) or not node['pages']
                            or not all(isinstance(p, int) and p >= 1 for p in node['pages'])):
        errors.append(f'{where}.pages: 必须是正整数数组')
    flag_errors(node, where, errors)
    if 'parts' in node:
        parts = node['parts']
        if not isinstance(parts, list) or not parts:
            errors.append(f'{where}.parts: 必须是非空数组')
            return
        ids = [part.get('id') for part in parts if isinstance(part, dict)]
        if len(ids) != len(set(ids)):
            errors.append(f'{where}.parts: 同级 id 重复')
        for part in parts:
            node_errors(part, f'{where}/{part.get("id") if isinstance(part, dict) else "?"}', context, errors)


def option_errors(option, where, context, errors):
    if not isinstance(option, dict) or set(option) != {'key', 'content'} or not isinstance(option['key'], str) \
            or not option['key']:
        errors.append(f'{where}: 选项必须是 {{key, content}}')
    else:
        content_errors(option['content'], f'{where}.content', context, errors)


def flag_errors(value, where, errors):
    if 'needs_review' in value and not isinstance(value['needs_review'], bool):
        errors.append(f'{where}.needs_review: 必须是布尔值')
    if 'notes' in value and (not isinstance(value['notes'], list) or not value['notes']
                             or not all(isinstance(n, str) and n for n in value['notes'])):
        errors.append(f'{where}.notes: 必须是非空字符串数组')
    if value.get('needs_review') and not value.get('notes'):
        errors.append(f'{where}: needs_review 必须附 notes')


def unit_errors(unit, value, context):
    errors = []
    if unit['kind'] == 'question':
        node_errors(value, unit['id'], context, errors)
    elif unit['kind'] == 'material':
        if not isinstance(value, dict):
            return [f'{unit["id"]}: 材料必须是对象']
        for key in sorted(set(value) - context['shape']['material']):
            errors.append(f'{unit["id"]}: 不允许的字段 {key}')
        if value.get('kind') not in context['shape']['material_kinds']:
            errors.append(f'{unit["id"]}: kind 不合法')
        if 'content' not in value:
            errors.append(f'{unit["id"]}: 缺少 content')
        else:
            content_errors(value['content'], f'{unit["id"]}.content', context, errors)
        flag_errors(value, unit['id'], errors)
    else:
        if not isinstance(value, list) or not value:
            return [f'{unit["id"]}: 共用选项必须是非空数组']
        for position, option in enumerate(value):
            option_errors(option, f'{unit["id"]}[{position}]', context, errors)
    return errors


def walk(node):
    yield node
    for part in node.get('parts') or []:
        if isinstance(part, dict):
            yield from walk(part)


def own(unit, value):
    """Set the fields the program owns; returns (value, errors)."""
    value = copy.deepcopy(value)
    errors = []
    if unit['kind'] == 'question' and isinstance(value, dict):
        value['id'] = unit['id']
        value.pop('pages', None)
        if unit['pages']:
            value['pages'] = unit['pages']
        nodes = list(walk(value))
        for node in nodes:
            answer = node.get('answer')
            if isinstance(answer, dict):
                if unit.get('answer_source'):
                    answer['source'] = unit['answer_source']
                else:
                    errors.append(f'{unit["id"]}/{node.get("id")}: 没有给出答案区域，却输出了答案')
        used = {m for node in nodes for m in node.get('materials', []) if isinstance(node.get('materials'), list)}
        missing = [m for m in unit.get('materials', []) if m not in used]
        if missing:
            value['materials'] = list(value.get('materials', [])) + missing
        if unit.get('option_set') and not any('option_set' in node or 'options' in node for node in nodes):
            value['option_set'] = unit['option_set']
        value = {key: value[key] for key in QUESTION_ORDER if key in value} | value
    elif unit['kind'] == 'material' and isinstance(value, dict):
        if value.get('kind') is None:
            value['kind'] = unit['material_kind']
        value.pop('pages', None)
        if unit['pages']:
            value['pages'] = unit['pages']
    return value, errors


def node_at(value, path):
    """(container, key) addressing a node inside one unit; path '' is the root."""
    node = value
    for part in [p for p in path.split('/') if p]:
        siblings = node.get('parts') if isinstance(node, dict) else None
        found = next((i for i, n in enumerate(siblings or []) if isinstance(n, dict) and n.get('id') == part), None)
        if found is None:
            raise ValueError(f'节点不存在：{path}')
        node = siblings[found]
    return node


def apply_ops(value, ops):
    """Apply a review's edit ops to a copy of one unit; any bad op rejects the batch."""
    if not isinstance(ops, list):
        raise ValueError('ops 必须是数组')
    root = {'value': copy.deepcopy(value)}
    for number, op in enumerate(ops, 1):
        try:
            path = str(op.get('path') or '')
            kind = op['op']
            if kind == 'replace':
                if not path:
                    root['value'] = copy.deepcopy(op['value'])
                    continue
                parent_path, _, last = path.rpartition('/')
                siblings = node_at(root['value'], parent_path)['parts']
                index = next(i for i, n in enumerate(siblings) if n.get('id') == last)
                siblings[index] = copy.deepcopy(op['value'])
            elif kind in ('set', 'unset'):
                node = node_at(root['value'], path)
                if not isinstance(node, dict) or not isinstance(op['field'], str):
                    raise ValueError('目标不是对象')
                if kind == 'set':
                    node[op['field']] = copy.deepcopy(op['value'])
                else:
                    node.pop(op['field'], None)
            else:
                raise ValueError(f'未知操作 {kind!r}')
        except (KeyError, TypeError, AttributeError, StopIteration) as error:
            raise ValueError(f'第 {number} 个操作格式错误：{error!r}') from error
        except ValueError as error:
            raise ValueError(f'第 {number} 个操作：{error}') from error
    return root['value']


def findings(unit, value, option_sets=None):
    """Heuristic problems that a reviewer must look at; not errors on their own."""
    found = list(unit.get('findings', []))
    if unit['kind'] != 'question' or not isinstance(value, dict):
        return found
    option_sets = option_sets or {}

    def visit(node, inherited, path):
        option_set = node.get('option_set', inherited)
        if node.get('needs_review'):
            found.append(f'{path}: 提取时标记 needs_review：{"；".join(node.get("notes") or [])}')
        parts = node.get('parts') or []
        scores = [part.get('score') for part in parts]
        if parts and isinstance(node.get('score'), (int, float)) and all(isinstance(s, (int, float)) for s in scores) \
                and abs(sum(scores) - node['score']) > 1e-9:
            found.append(f'{path}: 小问分值之和 {sum(scores):g} 与总分 {node["score"]:g} 不符')
        if node.get('type') in ('single_choice', 'multiple_choice'):
            options = node.get('options') or option_sets.get(option_set)
            if options is None and not option_set:
                found.append(f'{path}: 选择题没有选项')
            keys = [option.get('key') for option in options or [] if isinstance(option, dict)]
            if options is not None and (len(keys) < 2 or len(set(keys)) != len(keys)):
                found.append(f'{path}: 选项数量或选项字母异常：{keys}')
            elif keys and all(len(k) == 1 and k.isalpha() for k in keys) \
                    and keys != [chr(ord(keys[0]) + i) for i in range(len(keys))]:
                found.append(f'{path}: 选项字母不连续：{keys}')
            choices = (node.get('answer') or {}).get('choices') or []
            if keys and set(choices) - set(keys):
                found.append(f'{path}: 答案 {choices} 不在选项 {keys} 中')
            if node['type'] == 'single_choice' and len(choices) > 1:
                found.append(f'{path}: 单选题给了多个答案 {choices}')
        for part in parts:
            if isinstance(part, dict):
                visit(part, option_set, f'{path}/{part.get("id")}')

    visit(value, None, unit['id'])
    return found


def flagged(value):
    """True when any node of a unit still says needs_review."""
    if isinstance(value, dict):
        return bool(value.get('needs_review')) or any(flagged(v) for k, v in value.items() if k == 'parts')
    if isinstance(value, list):
        return any(flagged(v) for v in value)
    return False


def rename_assets(data):
    """Rewrite internal asset ids to a001, a002... in order of first use; return {internal: final}."""
    mapping = {}

    def visit(value):
        if isinstance(value, dict):
            if isinstance(value.get('asset'), str):
                value['asset'] = mapping.setdefault(value['asset'], f'a{len(mapping) + 1:03d}')
            for nested in value.values():
                visit(nested)
        elif isinstance(value, list):
            for nested in value:
                visit(nested)

    for name in ('materials', 'option_sets', 'questions'):
        visit(data.get(name))
    return mapping


def task_errors(task, data, out, root, page_count):
    """Checks tying a paper to its task, beyond the generic semantic checks."""
    errors = []
    for name, expected in task['paper_metadata'].items():
        if data.get('paper', {}).get(name) != expected:
            errors.append(f'paper.{name} 与清单不符')
    source = data.get('source', {})
    allowed = {(Path(root) / p).resolve() for p in task['source_files']}
    for value in [source.get('file', '')] + [a.get('file', '') for a in source.get('answer_files', [])]:
        if (Path(out) / value).resolve() not in allowed:
            errors.append(f'来源不属于本任务：{value}')
    if source.get('page_count') != page_count:
        errors.append(f'page_count {source.get("page_count")} 与原卷页数 {page_count} 不符')
    for path, expected in task['source_hashes'].items():
        if digest(Path(root) / path) != expected:
            errors.append(f'原卷已改变：{path}')
    base = (Path(out) / 'assets').resolve()
    for asset_id, asset in data.get('assets', {}).items():
        if not (Path(out) / asset.get('path', '')).resolve().is_relative_to(base):
            errors.append(f'资源不在 assets/ 内：{asset_id}')
        if not asset.get('sha256'):
            errors.append(f'资源缺少 SHA-256：{asset_id}')
    return errors


def relative(path, start):
    return os.path.relpath(path, start).replace('\\', '/')
