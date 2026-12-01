"""Independent review of results already in parsed/ (draft / needs_review), without re-extraction.

Standard library only; local parse and images go through the same media object
as extraction (local_parse.LocalMedia in production, a fake in tests).

  select()          parsed/ directories by status/key/subject/year, with source files hash-checked
  ReviewPipeline    one review unit per material, option set and top-level question:
                    whole pages listed in the node's `pages`, plus the pages that hold its
                    answer, the existing figures it references, and its JSON; strong model only;
                    the usual reject -> edit ops -> re-review loop, at most max_rounds repairs.

Figures are never cropped, replaced or created here: a review that asks for that
sends the unit to the human queue. verified results are never selected or written.
"""
import copy
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import checks
import layout
import paper_io
import prompts
import validate_exam_paper as validator
from gateway import Paused
from orchestrator import PIPELINE_VERSION, Pipeline, describe, read_review, unit_record

STATUSES = ('draft', 'needs_review')
ANSWER_HEADINGS = ('参考答案', '答案及评分', '答案与评分', '答案与解析', '答案解析', '试题答案', '评分参考', '参考解答',
                   '评分标准', '答案和解析')
ANSWER_WORDS = ('答案', '解析', '评分', '故选', '【详解】')
MAX_MATCHED_PAGES = 4      # answer pages attached when the label is found on them
MAX_FALLBACK_PAGES = 8     # answer pages attached when it is not; above this none, and the unit says so

SCOPE = ('复核已有结果：下面的“区域”图片是本单元所在的整页，“答案区域”是答案/解析所在的整页；'
         '页面上可能还有其他题目，只核对本单元，不要输出其他题目。'
         '待复核 JSON 里的配图 ID 是本卷已有的配图文件（下附图片），本次不能新建、重新裁剪或替换配图，不要输出 new_assets：'
         '配图缺失、裁剪不完整或归属错误时给 blocked，并在 issues 中说明。'
         '节点带 needs_review 时，若对照原卷确认问题不存在或已在 ops 中改正，用 unset 删除该节点的 needs_review'
         '（notes 中仍有价值的原卷说明可以保留）；仍无法确认时给 blocked。')


# ---------- selection ----------

def unit_count(data):
    return len(data.get('materials') or {}) + len(data.get('option_sets') or {}) + len(data.get('questions') or [])


def _source(root, directory, record, label):
    """(path relative to root, sha256) of one source file, or a problem string."""
    relative = record.get('file') if isinstance(record, dict) else None
    if not isinstance(relative, str) or not relative:
        return None, f'missing_source: {label} 没有 file'
    path = (directory / relative).resolve()
    shown = os.path.relpath(path, root).replace(os.sep, '/')
    if not path.is_file() or path.stat().st_size == 0:
        return None, f'missing_source: {shown}'
    if checks.digest(path) != record.get('sha256'):
        return None, f'hash_mismatch: {shown}'
    return shown, None


def select(root, keys=None, subject=None, year=None, statuses=('draft',), limit=None):
    """Review tasks from parsed/. Returns (tasks, skipped); verified papers are never returned."""
    root = Path(root).resolve()
    statuses = set(statuses or ('draft',)) - {'verified'}
    tasks, skipped, seen = [], [], set()
    for file in sorted((root / 'parsed').rglob('paper.json')):
        directory = file.parent
        status = paper_io.status(directory)
        if status not in statuses:
            continue
        try:
            index = paper_io.read_json(file)
        except (OSError, ValueError) as error:
            skipped.append({'entry_key': None, 'output_dir': directory.relative_to(root).as_posix(),
                            'reason': f'unreadable: {error}'})
            continue
        paper = index.get('paper') or {}
        key = paper.get('id')
        if keys and key not in set(keys):
            continue
        if subject and paper.get('subject') != subject:
            continue
        if year and str(paper.get('year')) != str(year):
            continue
        tasks.append({'entry_key': key, 'output_dir': directory.relative_to(root).as_posix(), 'status': status,
                      'index': index})
    if limit:
        tasks = tasks[:limit]
    ready = []
    for task in tasks:
        index, key = task.pop('index'), task['entry_key']
        directory = root / task['output_dir']
        problem = None
        if index.get('format') != paper_io.V2:
            problem = 'not_v2: 不是 v2 目录，先转换'
        elif not key:
            problem = 'no_paper_id'
        elif key in seen:
            problem = 'duplicate_entry_key'
        sources, hashes = [], {}
        source = index.get('source') or {}
        for label, record in [('source', source)] + [(f'answer_files[{i}]', r)
                                                     for i, r in enumerate(source.get('answer_files') or [])]:
            if problem:
                break
            relative, problem = _source(root, directory, record, label)
            if relative:
                sources.append(relative)
                hashes[relative] = record['sha256']
        if problem:
            skipped.append({**task, 'reason': problem})
            continue
        seen.add(key)
        try:
            data = paper_io.load(directory)
        except (OSError, ValueError) as error:
            skipped.append({**task, 'reason': f'unreadable: {error}'})
            continue
        ready.append({**task, 'source_files': sources, 'source_hashes': hashes,
                      'paper_metadata': dict(index.get('paper') or {}), 'digest': paper_io.digest(directory),
                      'units': unit_count(data)})
    return ready, skipped


# ---------- answer pages ----------

def label_number(label):
    match = re.search(r'\d+', str(label or ''))
    return match.group() if match else None


def label_on(text, number):
    """Does one line start the answer of question `number`, or list it in an answer table row?"""
    if re.search(rf'(?:^|\s){number}\s*[．.、，,:：](?!\d)|第\s*{number}\s*题', text):
        return True
    numbers = re.findall(r'\d+', text)
    return len(numbers) >= 4 and number in numbers and all(len(n) <= 2 for n in numbers)


def is_heading(text):
    """A short line naming an answer section, e.g. '东城区2024高三一模生物参考答案'."""
    text = text.strip()
    return len(text) <= 60 and any(phrase in text for phrase in ANSWER_HEADINGS)


def answer_pool(bundle, lines, content_pages):
    """Pages that may hold answers, in order: every answer-file page; the primary from its
    first answer heading to the end; or, with no heading, non-question pages with answer words."""
    texts = {}
    for line in lines:
        texts.setdefault((line['source'], line['page']), []).append(line['text'])
    order = sorted((p['source'], p['page']) for p in bundle['pages'])
    pool = [key for key in order if key[0] != 1]
    primary = [key for key in order if key[0] == 1]
    first = next((key for key in primary if any(is_heading(t) for t in texts.get(key, []))), None)
    if first:
        pool += [key for key in primary if key >= first and texts.get(key)]
    else:
        pool += [key for key in primary if key[1] not in content_pages
                 and any(word in t for t in texts.get(key, []) for word in ANSWER_WORDS)]
    return sorted(pool), texts


def answer_pages(number, next_number, pool, texts):
    """Pool pages on which the label is found, plus the page after the last one when the
    next question's answer does not start on it (the answer may run on). [] if never found."""
    if not number:
        return []
    matched = [key for key in pool if any(label_on(t, number) for t in texts.get(key, []))]
    if not matched:
        return []
    last = pool.index(matched[-1])
    if last + 1 < len(pool) and not (next_number and any(label_on(t, next_number) for t in texts.get(matched[-1], []))):
        matched.append(pool[last + 1])
    return matched[:MAX_MATCHED_PAGES]


def has_answer(value):
    if isinstance(value, dict):
        return 'answer' in value or 'analysis' in value or any(has_answer(p) for p in value.get('parts') or [])
    return False


def references(node, name):
    found = []
    for item in checks.walk(node) if isinstance(node, dict) else []:
        values = item.get(name)
        values = values if isinstance(values, list) else [values] if isinstance(values, str) else []
        found += [v for v in values if v not in found]
    return found


def asset_ids(value):
    found = []
    if isinstance(value, dict):
        if isinstance(value.get('asset'), str) and value['asset'] not in found:
            found.append(value['asset'])
        for nested in value.values():
            found += [v for v in asset_ids(nested) if v not in found]
    elif isinstance(value, list):
        for nested in value:
            found += [v for v in asset_ids(nested) if v not in found]
    return found


# ---------- pipeline ----------

class ReviewPipeline(Pipeline):
    kind = 'review'

    def precheck(self, task):
        key, out = task['entry_key'], self.out(task)
        self.store.paper(key, output_dir=str(task['output_dir']))
        if paper_io.status(out) == 'verified':
            self.store.paper(key, status='skipped_verified')
            return 'skipped_verified'
        if paper_io.digest(out) != task['digest']:
            self.store.paper(key, status='changed', detail='选择之后结果目录被改动，未复核')
            return 'changed'
        return None

    def process(self, task, parsed):
        try:
            return self.review_paper(task, parsed)
        finally:
            self.store.finish(task['entry_key'])

    def review_paper(self, task, parsed):
        key = task['entry_key']
        try:
            bundle = parsed.result()
            self.store.paper(key, status='parsed')
            out = self.out(task)
            data = paper_io.load(out)
            log = paper_io.read_dir(out)[2]
            units, plan = self.review_units(task, bundle, data)
            states = {u['id']: {'value': copy.deepcopy(u['value']), 'status': 'extracted', 'rounds': 0}
                      for u in units}
            option_sets = {u['id']: states[u['id']]['value'] for u in units if u['kind'] == 'option_set'}
            self.store.paper(key, status='reviewing', mode='review')
            self.parallel(lambda unit: self.verify(task, bundle, plan, unit, states[unit['id']], option_sets), units)
            return self.finish_review(task, bundle, data, log, units, states)
        except Paused as error:
            self.store.paper(key, status='paused', detail=str(error)[:2000])
            return 'paused'
        except Exception as error:
            self.store.paper(key, status='failed', detail=f'{type(error).__name__}: {error}'[:2000])
            self.log(f'FAILED {key} {type(error).__name__}: {error}')
            return 'failed'

    # ---------- units ----------

    def review_units(self, task, bundle, data):
        out = self.out(task)
        lines, _, _ = layout.number_lines(bundle)
        pages = {(p['source'], p['page']): p for p in bundle['pages']}
        questions = data.get('questions') or []
        content = {n for node in questions + list((data.get('materials') or {}).values())
                   for n in (node.get('pages') or []) if isinstance(n, int)}
        pool, texts = answer_pool(bundle, lines, content)

        def users(name, target):
            return sorted({p for q in questions if target in references(q, name) for p in q.get('pages') or []})

        assets = data.get('assets') or {}
        stubs = [{'id': mid, 'material_kind': m.get('kind'), 'text': next(iter(strings(m.get('content'))), '')}
                 for mid, m in (data.get('materials') or {}).items()]
        plan = {'mode': 'review', 'units': stubs}
        specs = [('material', mid, None, m, m.get('pages') or users('materials', mid))
                 for mid, m in (data.get('materials') or {}).items()]
        specs += [('option_set', oid, None, o, users('option_set', oid))
                  for oid, o in (data.get('option_sets') or {}).items()]
        specs += [('question', q.get('id'), position, q, q.get('pages') or []) for position, q in enumerate(questions)]
        numbers = [label_number(q.get('label')) for q in questions]
        units = []
        for kind, unit_id, position, value, view in specs:
            findings, blocked = [], []
            view = [n for n in view if isinstance(n, int)]
            missing = [n for n in view if (1, n) not in pages]
            if missing:
                blocked.append(f'pages {missing} 超出原卷页数')
            if not view:
                blocked.append('节点没有 pages，无法定位原卷页')
            regions = [self.page_region(pages[(1, n)]) for n in view if (1, n) in pages]
            shown = {(1, n) for n in view}
            wanted = []
            if kind == 'question':
                number = label_number(value.get('label'))
                following = numbers[position + 1] if position + 1 < len(numbers) else None
                wanted = answer_pages(number, following, pool, texts)
                if not wanted and has_answer(value):
                    if len(pool) <= MAX_FALLBACK_PAGES:
                        wanted = list(pool)
                        if pool:
                            findings.append('程序未能按题号定位答案页，附上了全部答案/解析页')
                    else:
                        findings.append(f'程序未能定位答案页（候选 {len(pool)} 页过多，未附答案页）；若下列图片中看不到本题答案，给 blocked')
            answer_regions = [self.page_region(pages[k]) for k in wanted if k not in shown and k in pages]
            sources = [a.get('source') for node in checks.walk(value) for a in [node.get('answer')]
                       if isinstance(a, dict) and a.get('source')] if kind == 'question' else []
            answer_source = max(set(sources), key=sources.count) if sources else (
                ('answer_document' if any(r['source'] != 1 for r in answer_regions) else 'question_document')
                if answer_regions else None)
            candidates = []
            for asset_id in asset_ids(value):
                record = assets.get(asset_id)
                file = out / (record or {}).get('path', '') if record else None
                if not record or not file.is_file():
                    findings.append(f'配图 {asset_id} 的文件不存在')
                    continue
                digest = checks.digest(file)
                if digest != record.get('sha256'):
                    findings.append(f'配图 {asset_id} 的文件与 paper.json 记录的 SHA-256 不符')
                candidates.append({'id': asset_id, 'source': 1, 'page': record.get('page'), 'crop': str(file),
                                   'sha256': digest, 'bbox': record.get('bbox')})
            materials = references(value, 'materials') if kind == 'question' else []
            option_sets = references(value, 'option_set') if kind == 'question' else []
            units.append({
                'id': unit_id, 'kind': kind, **({'label': value.get('label')} if kind == 'question' else {}),
                'position': position, 'value': value, 'scope': SCOPE,
                'pages': list(value.get('pages') or []) if isinstance(value, dict) else [],
                'material_kind': value.get('kind') if kind == 'material' else None,
                'regions': regions, 'answer_regions': answer_regions, 'answer_source': answer_source,
                'text': page_text(texts, [(r['source'], r['page']) for r in regions]),
                'answer_text': page_text(texts, [(r['source'], r['page']) for r in answer_regions]),
                'routes': sorted({pages[(r['source'], r['page'])]['route'] for r in regions + answer_regions}),
                'candidates': candidates, 'new_assets': [],
                'materials': materials, 'option_set': option_sets[0] if len(option_sets) == 1 else None,
                'allowed': {'assets': {c['id'] for c in candidates} | set(asset_ids(value)),
                            'materials': set(data.get('materials') or {}),
                            'option_sets': set(data.get('option_sets') or {})},
                'findings': findings, 'blocked': blocked})
        return units, plan

    @staticmethod
    def page_region(page):
        width, height = page['size_px']
        return {'source': page['source'], 'page': page['page'], 'box': [0, 0, width, height],
                'crop': page['image'], 'sha256': page['image_sha256'], 'route': page['route']}

    def context(self, unit):
        return {'shape': checks.shape(self.docs), **unit['allowed']}

    def checked(self, unit, body, specs):
        """No new figures; and the reviewer may drop a material/option-set reference."""
        return super().checked({**unit, 'materials': [], 'option_set': None}, body, None)

    def unit_findings(self, unit, value, option_sets):
        local = checks.unit_errors(unit, value, self.context(unit))
        return checks.findings(unit, value, option_sets) + [f'本地检查：{error}' for error in local]

    def verify(self, task, bundle, plan, unit, state, option_sets):
        key = task['entry_key']
        value = state['value']
        state.update(review_model=self.gw.model('strong'), seen=[])
        if unit['blocked']:
            state.update(status='human_queue', issues=list(unit['blocked']))
            self.store.unit(key, unit['id'], kind=unit['kind'], label=unit.get('label'), status='human_queue',
                            tier='verify', rounds=0, detail=json.dumps(unit['blocked'], ensure_ascii=False))
            return
        found = self.unit_findings(unit, value, option_sets)
        history, rounds = [], 0
        while True:
            messages = prompts.review_messages(self.docs, task, bundle, unit, plan, value, found, 'strong', history)
            verdict = self.gw.call('verify' if not rounds else 'verify_repair', messages, 'strong', key, unit['id'],
                                   schema='review')
            state['seen'] = list(found)
            decision, issues, ops = read_review(verdict)
            if isinstance(verdict, dict) and verdict.get('new_assets'):
                state.update(status='human_queue', issues=[describe(i) for i in issues]
                             + ['复核要求新建或重新裁剪配图；复核命令不改配图，需人工处理'])
                break
            if decision == 'accept':
                if checks.flagged(value):
                    state.update(status='human_queue', issues=['复核通过但节点仍标记 needs_review'])
                else:
                    state['status'] = 'passed'
                break
            if decision != 'reject' or not ops or rounds >= self.settings.max_rounds:
                state.update(status='human_queue', issues=[describe(issue) for issue in issues]
                             or [f'复核结论 {decision}，没有可执行的修改'])
                break
            rounds += 1
            try:
                repaired, errors = self.checked(unit, checks.apply_ops(value, ops), None)
                if errors:
                    raise ValueError('；'.join(errors))
            except ValueError as error:
                history.append({'round': rounds, 'issues': issues, 'rejected_ops': str(error)[:1000]})
                continue
            value = repaired
            found = self.unit_findings(unit, value, option_sets)
            history.append({'round': rounds, 'issues': issues})
        state.update(value=value, rounds=rounds)
        self.store.unit(key, unit['id'], kind=unit['kind'], label=unit.get('label'), status=state['status'],
                        tier='verify', rounds=rounds,
                        detail=json.dumps(state.get('issues'), ensure_ascii=False) if state.get('issues') else None)

    # ---------- write back ----------

    def finish_review(self, task, bundle, data, log, units, states):
        key, out = task['entry_key'], self.out(task)
        result = copy.deepcopy(data)
        final_sets = {u['id']: states[u['id']]['value'] for u in units if u['kind'] == 'option_set'}
        problems = []
        for unit in units:
            state = states[unit['id']]
            value = copy.deepcopy(state['value'])
            if state['status'] == 'passed':
                unseen = [f for f in self.unit_findings(unit, value, final_sets) if f not in state.get('seen', [])]
                problems += [f'{unit["id"]}: 复核后出现新的自动检查提示：{f}' for f in unseen]
            elif isinstance(value, dict):
                value['needs_review'] = True
                value['notes'] = list(dict.fromkeys(list(value.get('notes') or [])
                                                    + [str(i) for i in state.get('issues') or ['未通过复核']]))
            if unit['kind'] == 'question':
                result['questions'][unit['position']] = value
            elif unit['kind'] == 'material':
                result['materials'][unit['id']] = value
            else:
                result['option_sets'][unit['id']] = value
        held = [u for u in units if states[u['id']]['status'] != 'passed']
        records = {u['id']: unit_record(u, states[u['id']]) for u in units}
        run = self.processing_run(key)
        previous = (log.get('processing') or {}).get('runs') or []
        processing = {'runs': list(previous) + ([run] if run else [])}
        page_count = sum(page['source'] == 1 for page in bundle['pages'])
        try:
            index, questions, new_log = paper_io.split(result)
            new_log.update(units=records, processing=processing)
            errors = validator.check_v2(index, questions, new_log,
                                        validator.V2_SCHEMA if self.settings.schema else None)
        except ImportError:
            errors = ['jsonschema 未安装，无法完成 Schema 校验']
        errors += validator.check_semantics(result, out)[0] + checks.task_errors(task, result, out, self.root, page_count)
        verified = not held and not problems and not errors
        extraction = result['extraction']
        extraction['status'] = 'verified' if verified else 'needs_review'
        today = datetime.now(timezone.utc).date().isoformat()
        repaired = sum(1 for u in units if states[u['id']].get('rounds'))
        summary = (f'{today} 管线复核（{PIPELINE_VERSION} review，提示词 {prompts.PROMPT_VERSION}，'
                   f'复核模型 {self.gw.model("strong")}）：{len(units)} 个单元逐一对照原卷整页复核，'
                   f'{len(units) - len(held)} 个通过（其中 {repaired} 个经返修），{len(held)} 个待人工处理；未改动配图。')
        notes = list(extraction.get('notes') or []) + [summary]
        notes += [f'待人工处理：{u["id"]}（{u.get("label") or u["kind"]}）' for u in held]
        notes += problems + [f'校验：{e}' for e in errors[:50]]
        extraction['notes'] = list(dict.fromkeys(notes))
        index, questions, new_log = paper_io.split(result)
        new_log.update(units=records, processing=processing)
        if paper_io.status(out) == 'verified':
            raise RuntimeError('输出目录在复核期间被标为 verified，不覆盖')
        if paper_io.digest(out) != task['digest']:
            raise RuntimeError('结果目录在复核期间被改动，不覆盖')
        paper_io.write_dir(out, index, questions, new_log)
        status = extraction['status']
        # written_digest stays as it was: a reviewed foreign result is still kept by `run` unless --replace-drafts.
        self.store.paper(key, status=status,
                         detail=json.dumps(extraction['notes'][-20:], ensure_ascii=False) if not verified else None)
        if not verified:
            self.write_queue_page(task, units, states, extraction['notes'])
        self.log(f'{status.upper()} {key}')
        return status


def strings(value):
    """Plain strings of a content value, first one first (for the material reference line)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def page_text(texts, keys):
    return '\n'.join(f'【来源 {s} 第 {p} 页】\n' + '\n'.join(texts.get((s, p), [])) for s, p in keys)
