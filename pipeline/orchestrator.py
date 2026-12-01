"""The question-level pipeline: queues, per-unit extraction, tiered review, accept.

Standard library only; everything that needs PyMuPDF/Pillow/ONNX sits behind
the media object (local_parse.LocalMedia in production, a fake in tests).

  parse pool  (ocr_slots threads)   local parse, CPU-bound, runs ahead
  paper pool  (one driver per paper) outline -> units -> assemble -> accept
  call pool   (--parallel threads)  every job that makes model calls

Resume needs no checkpoint files: every model response is in the
content-addressed cache, so rerunning a paper replays finished calls for free.
"""
import concurrent.futures
import copy
import html
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import checks
import layout
import paper_io
import prompts
import risk
import validate_exam_paper as validator
from gateway import Paused

PIPELINE_VERSION = 'pipeline-v2'
NEW_ASSET = re.compile(r'^ax[A-Za-z0-9_-]{0,20}$')
OUTPUT_KEY = {'question': 'question', 'material': 'material', 'option_set': 'options'}


@dataclass
class Settings:
    parallel: int = 8
    ocr_slots: int = 1
    max_rounds: int = 2
    replace_drafts: bool = False
    schema: bool = True     # run JSON Schema on the result; needs jsonschema
    policy: risk.Policy = field(default_factory=risk.Policy)


class Pipeline:
    kind = 'extract'     # processing.runs[].kind written to log.json

    def __init__(self, root, docs, media, gateway, store, settings, queue_dir, log=print):
        self.root, self.docs, self.media = Path(root), Path(docs), media
        self.gw, self.store, self.settings = gateway, store, settings
        self.queue_dir, self.log = Path(queue_dir), log
        self.calls = None

    def out(self, task):
        return self.root / task['output_dir']

    # ---------- queues ----------

    def run(self, tasks):
        results = {}
        with concurrent.futures.ThreadPoolExecutor(self.settings.ocr_slots) as parse_pool, \
                concurrent.futures.ThreadPoolExecutor(self.settings.parallel) as calls, \
                concurrent.futures.ThreadPoolExecutor(max(2, self.settings.parallel)) as papers:
            self.calls = calls
            jobs = {}
            for task in tasks:
                skipped = self.precheck(task)
                if skipped:
                    results[task['entry_key']] = skipped
                    continue
                parsed = parse_pool.submit(self.start, task)
                jobs[papers.submit(self.process, task, parsed)] = task['entry_key']
            for future in concurrent.futures.as_completed(jobs):
                results[jobs[future]] = future.result()
        return results

    def parse_only(self, tasks):
        with concurrent.futures.ThreadPoolExecutor(self.settings.ocr_slots) as pool:
            jobs = {pool.submit(self.parse, task): task['entry_key']
                    for task in tasks if Path(task['source_files'][0]).suffix.lower() == '.pdf'}
            for future in concurrent.futures.as_completed(jobs):
                try:
                    future.result()
                    self.log(f'PARSED {jobs[future]}')
                except Exception as error:
                    self.log(f'PARSE_FAILED {jobs[future]} {type(error).__name__}: {error}')

    def parallel(self, function, items, *args):
        return [future.result() for future in [self.calls.submit(function, *args, item) for item in items]]

    def precheck(self, task):
        key, out = task['entry_key'], self.out(task)
        self.store.paper(key, output_dir=str(task['output_dir']))
        if paper_io.status(out) == 'verified':
            self.store.paper(key, status='skipped_verified')
            return 'skipped_verified'
        written = self.store.get_paper(key).get('written_digest')
        if (out / 'paper.json').is_file() and not self.settings.replace_drafts and paper_io.digest(out) != written:
            self.store.paper(key, status='kept_existing',
                             detail='已有不是本管线写入或之后被人改过的结果；确认可覆盖后用 --replace-drafts')
            return 'kept_existing'
        if Path(task['source_files'][0]).suffix.lower() != '.pdf':
            self.store.paper(key, status='unsupported', detail='主文件不是 PDF')
            return 'unsupported'
        return None

    def start(self, task):
        """Open the paper's processing run (its clock includes local parse), then parse."""
        self.store.begin(task['entry_key'], self.kind)
        return self.parse(task)

    def processing_run(self, key):
        """Close the paper's run and return its log.json processing.runs record."""
        run = self.store.finish(key)
        if run is None:
            return None
        return {'kind': run['kind'], 'pipeline': PIPELINE_VERSION, 'prompt_version': prompts.PROMPT_VERSION,
                **{name: value for name, value in run.items() if name != 'kind'}}

    def parse(self, task):
        started = time.monotonic()
        bundle = self.media.parse(task)
        self.store.call(task['entry_key'], None, 'parse', 'local', {}, time.monotonic() - started,
                        bool(bundle.get('cached')))
        return bundle

    def process(self, task, parsed):
        try:
            return self.extract_paper(task, parsed)
        finally:
            self.store.finish(task['entry_key'])   # no-op when accept already closed the run

    def extract_paper(self, task, parsed):
        key = task['entry_key']
        try:
            bundle = parsed.result()
            self.store.paper(key, status='parsed')
            lines, figures, pages = layout.number_lines(bundle)
            plan = self.calls.submit(self.outline, task, bundle, lines, pages).result()
            if plan is None:
                self.store.paper(key, status='outline_failed', detail='大纲和题号锚点都无法确定题目')
                return 'outline_failed'
            units = layout.build_units(plan, lines, figures, pages)
            self.crop_regions(units, pages)
            self.store.paper(key, status='extracting', mode=plan['mode'])
            states = dict(zip([u['id'] for u in units], self.parallel(self.extract, units, task, bundle, plan)))
            option_sets = {u['id']: states[u['id']]['value'] for u in units
                           if u['kind'] == 'option_set' and states[u['id']]['status'] == 'extracted'}
            for unit in units:
                state = states[unit['id']]
                state['findings'] = checks.findings(unit, state['value'], option_sets)
            self.store.paper(key, status='reviewing')
            self.parallel(lambda unit: self.review(task, bundle, plan, unit, states[unit['id']], option_sets), units)
            return self.accept(task, bundle, plan, units, states, pages)
        except Paused as error:
            self.store.paper(key, status='paused', detail=str(error)[:2000])
            return 'paused'
        except Exception as error:
            self.store.paper(key, status='failed', detail=f'{type(error).__name__}: {error}'[:2000])
            self.log(f'FAILED {key} {type(error).__name__}: {error}')
            return 'failed'

    # ---------- stages ----------

    def outline(self, task, bundle, lines, pages):
        """One cheap call; one retry with the problems; then whole-page mode."""
        outline, problems = {}, None
        for _ in range(2):
            messages = prompts.outline_messages(self.docs, task, bundle, lines, pages, problems)
            outline = self.gw.call('outline', messages, 'fast', task['entry_key'], schema='outline')
            plan, problems = layout.make_plan(outline if isinstance(outline, dict) else {}, lines)
            if not problems:
                return plan
            self.log(f'OUTLINE_REJECTED {task["entry_key"]}: {problems[:3]}')
        plan = layout.fallback_plan(outline if isinstance(outline, dict) else {}, lines)
        if plan:
            plan['notes'].append('大纲检查问题：' + '；'.join(problems[:5]))
        return plan

    def crop_regions(self, units, pages):
        for unit in units:
            for region in unit['regions'] + unit['answer_regions']:
                region['page_info'] = pages[(region['source'], region['page'])]
                region['crop'], region['sha256'] = self.crop(region['page_info'], region['box'])

    def crop(self, page, box):
        directory = Path(page['image']).parent / 'regions'
        destination = directory / f'{Path(page["image"]).stem}_{"_".join(str(round(v)) for v in box)}.png'
        return str(destination), self.media.crop(page['image'], box, destination)

    def context(self, unit):
        return {'shape': checks.shape(self.docs),
                'assets': {c['id'] for c in unit['candidates']} | {a['id'] for a in unit.get('new_assets', [])},
                'materials': set(unit.get('materials', [])),
                'option_sets': {unit['option_set']} if unit.get('option_set') else set()}

    def add_new_assets(self, unit, specs, body):
        """Crop figures the model asked for and give them paper-unique ids in body."""
        errors, renames = [], {}
        regions = unit['regions'] + unit['answer_regions']
        for spec in specs or []:
            name = spec.get('id') if isinstance(spec, dict) else None
            box = spec.get('box') if isinstance(spec, dict) else None
            number = spec.get('region') if isinstance(spec, dict) else None
            if not isinstance(name, str) or not NEW_ASSET.match(name):
                errors.append(f'new_assets id 必须以 ax 开头：{name!r}')
                continue
            if not (isinstance(box, list) and len(box) == 4 and all(isinstance(v, (int, float)) for v in box)
                    and 0 <= box[0] < box[2] <= 1000 and 0 <= box[1] < box[3] <= 1000):
                errors.append(f'new_assets {name}: box 须为 0–1000 内的 [x0,y0,x1,y1]')
                continue
            if not isinstance(number, int) or not 1 <= number <= len(regions):
                errors.append(f'new_assets {name}: region 不是区域序号')
                continue
            region = regions[number - 1]
            x0, y0, x1, y1 = region['box']
            pixels = [round(x0 + box[0] * (x1 - x0) / 1000), round(y0 + box[1] * (y1 - y0) / 1000),
                      round(x0 + box[2] * (x1 - x0) / 1000), round(y0 + box[3] * (y1 - y0) / 1000)]
            internal = f'ax{unit["id"]}_{name[2:] or "0"}'
            crop, sha256 = self.crop(region['page_info'], pixels)
            unit.setdefault('new_assets', [])
            unit['new_assets'] = [a for a in unit['new_assets'] if a['id'] != internal] + [
                {'id': internal, 'source': region['source'], 'page': region['page'], 'bbox': pixels,
                 'crop': crop, 'sha256': sha256, 'kind': 'figure'}]
            renames[name] = internal
        if renames:
            def visit(value):
                if isinstance(value, dict):
                    if value.get('asset') in renames:
                        value['asset'] = renames[value['asset']]
                    for nested in value.values():
                        visit(nested)
                elif isinstance(value, list):
                    for nested in value:
                        visit(nested)
            visit(body)
        return errors

    def checked(self, unit, body, specs):
        """Program-owned fields, new crops and local validation of one unit's content."""
        if body is None:
            return None, [f'输出缺少 "{OUTPUT_KEY[unit["kind"]]}"']
        body = copy.deepcopy(body)
        errors = self.add_new_assets(unit, specs, body)
        value, owned = checks.own(unit, body)
        return value, errors + owned + checks.unit_errors(unit, value, self.context(unit))

    def extract(self, task, bundle, plan, unit):
        key, errors, value = task['entry_key'], None, None
        for attempt in range(2):
            messages = prompts.extract_messages(self.docs, task, bundle, unit, plan, errors)
            raw = self.gw.call('extract' if not attempt else 'extract_retry', messages, 'fast', key, unit['id'],
                               schema=unit['kind'])
            raw = raw if isinstance(raw, dict) else {}
            value, errors = self.checked(unit, raw.get(OUTPUT_KEY[unit['kind']]), raw.get('new_assets'))
            if not errors:
                break
        status = 'extraction_failed' if errors else 'extracted'
        self.store.unit(key, unit['id'], kind=unit['kind'], label=unit.get('label'), status=status, rounds=0,
                        detail=json.dumps(errors, ensure_ascii=False) if errors else None)
        return {'value': value, 'status': status, 'issues': errors or [], 'rounds': 0}

    def review(self, task, bundle, plan, unit, state, option_sets):
        """Tiered review and targeted repair of one unit; never touches other units."""
        key, policy = task['entry_key'], self.settings.policy
        if state['status'] != 'extracted':
            return
        value, found = state['value'], state['findings']
        score, tier, reasons = risk.assess(unit, value, found, plan['mode'], policy)
        state.update(risk=score, tier=tier, reasons=reasons, seen=[])
        audit = tier == 'low' and risk.sampled(key, unit['id'], policy.sample_rate)
        if tier == 'low' and not audit:
            state['status'] = 'passed'
            self.store.unit(key, unit['id'], status='passed', tier=tier, risk=score)
            return
        model = 'fast' if tier == 'medium' else 'strong'
        state['review_model'] = self.gw.model(model)
        history, rounds = [], 0
        while True:
            messages = prompts.review_messages(self.docs, task, bundle, unit, plan, value, found,
                                               'strong' if model == 'strong' else 'light', history)
            verdict = self.gw.call('review' if not rounds else 're_review', messages, model, key, unit['id'],
                                   schema='review')
            state['seen'] = list(found)
            decision, issues, ops = read_review(verdict)
            if audit and not rounds:
                state['audit'] = 'pass' if decision == 'accept' else 'miss'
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
                repaired = checks.apply_ops(value, ops)
                repaired, errors = self.checked(unit, repaired, verdict.get('new_assets'))
                if errors:
                    raise ValueError('；'.join(errors))
            except ValueError as error:
                history.append({'round': rounds, 'issues': issues, 'rejected_ops': str(error)[:1000]})
                continue
            value = repaired
            found = checks.findings(unit, value, option_sets)
            history.append({'round': rounds, 'issues': issues})
        state.update(value=value, rounds=rounds)
        self.store.unit(key, unit['id'], status=state['status'], tier=tier, risk=score, rounds=rounds,
                        audit=state.get('audit'),
                        detail=json.dumps(state.get('issues'), ensure_ascii=False) if state.get('issues') else None)

    # ---------- accept ----------

    def accept(self, task, bundle, plan, units, states, pages):
        key, out = task['entry_key'], self.out(task)
        data, registry = self.compose(task, bundle, plan, units, states)
        problems = []
        for unit in units:
            state = states[unit['id']]
            if state['status'] == 'passed':
                unseen = [f for f in checks.findings(unit, state['value'], {
                    u['id']: states[u['id']]['value'] for u in units if u['kind'] == 'option_set'})
                    if f not in state.get('seen', [])]
                problems += [f'{unit["id"]}: 复核后出现新的自动检查提示：{f}' for f in unseen]
        mapping = checks.rename_assets(data)
        data['assets'] = self.write_assets(out, mapping, registry, pages)
        if not data['assets']:
            data.pop('assets')
        page_count = sum(page['source'] == 1 for page in bundle['pages'])
        records = {u['id']: unit_record(u, states[u['id']]) for u in units}
        try:
            index, questions, log = paper_io.split(data)
            log['units'] = records
            errors = validator.check_v2(index, questions, log,
                                        validator.V2_SCHEMA if self.settings.schema else None)
        except ImportError:
            errors = ['jsonschema 未安装，无法完成 Schema 校验']
        errors += validator.check_semantics(data, out)[0] + checks.task_errors(task, data, out, self.root, page_count)
        held = [u for u in units if states[u['id']]['status'] != 'passed']
        verified = not held and not problems and not errors
        extraction = data['extraction']
        extraction['status'] = 'verified' if verified else 'needs_review'
        notes = list(extraction.get('notes', []))
        notes += [f'待人工处理：{u["id"]}（{u.get("label", u["kind"])}）' for u in held]
        notes += problems + [f'校验：{e}' for e in errors[:50]]
        if notes:
            extraction['notes'] = notes
        index, questions, log = paper_io.split(data)
        log['units'] = records
        run = self.processing_run(key)
        if run:
            log['processing'] = {'runs': [run]}     # a fresh extraction starts a new history
        if paper_io.status(out) == 'verified':
            raise RuntimeError('输出目录在处理期间被标为 verified，不覆盖')
        paper_io.write_dir(out, index, questions, log)
        status = extraction['status']
        self.store.paper(key, status=status, written_digest=paper_io.digest(out),
                         detail=json.dumps(notes[-20:], ensure_ascii=False) if not verified else None)
        if not verified:
            self.write_queue_page(task, units, states, notes)
        self.log(f'{status.upper()} {key}')
        return status

    def compose(self, task, bundle, plan, units, states):
        """The v1-shaped paper: program fields plus each unit's content."""
        out = self.out(task)
        paper = dict(task['paper_metadata'])
        extra = plan.get('paper_extra') or {}
        if isinstance(extra.get('academic_year'), str) and re.fullmatch(r'\d{4}-\d{4}', extra['academic_year']):
            paper['academic_year'] = extra['academic_year']
        if isinstance(extra.get('exam_date'), str) and len(extra['exam_date']) >= 4:
            paper['exam_date'] = extra['exam_date']
        primary = task['source_files'][0]
        source = {'file': checks.relative(self.root / primary, out), 'sha256': task['source_hashes'][primary],
                  'page_count': sum(page['source'] == 1 for page in bundle['pages'])}
        answers = sorted({r['source'] for u in units for r in u['answer_regions']} - {1})
        if answers:
            source['answer_files'] = [{'file': checks.relative(self.root / task['source_files'][i - 1], out),
                                       'sha256': task['source_hashes'][task['source_files'][i - 1]]} for i in answers]
        notes = list(plan.get('notes', []))
        notes += [f'来源文件不是 PDF，未处理：{name}' for name in bundle.get('skipped_sources', [])]
        extraction = {'status': 'draft', 'tool': f'{PIPELINE_VERSION}（{bundle.get("version")}；提取 {self.gw.model("fast")}；'
                                                 f'复核 {self.gw.model("fast")} / {self.gw.model("strong")}）',
                      'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
        if notes:
            extraction['notes'] = notes
        data = {'format': paper_io.V1, 'paper': paper, 'source': source, 'extraction': extraction}
        materials, option_sets, questions, registry = {}, {}, [], {}
        for unit in units:
            state = states[unit['id']]
            for record in unit['candidates'] + unit.get('new_assets', []):
                registry[record['id']] = record
            value = copy.deepcopy(state['value'])
            if state['status'] != 'passed':
                issues = state.get('issues') or ['未通过复核']
                if unit['kind'] == 'question' and state['status'] == 'extraction_failed':
                    value = {'id': unit['id'], 'label': unit['label'], 'type': 'other'}
                    if unit['pages']:
                        value['pages'] = unit['pages']
                if isinstance(value, dict):
                    value['needs_review'] = True
                    value['notes'] = list(value.get('notes', [])) + [str(i) for i in issues]
            if unit['kind'] == 'question':
                questions.append(value)
            elif unit['kind'] == 'material' and isinstance(value, dict):
                materials[unit['id']] = value
            elif unit['kind'] == 'option_set' and isinstance(value, list):
                option_sets[unit['id']] = value
        if materials:
            data['materials'] = materials
        if option_sets:
            data['option_sets'] = option_sets
        data['questions'] = questions
        return data, registry

    def write_assets(self, out, mapping, registry, pages):
        assets = {}
        for internal, final in mapping.items():
            record = registry.get(internal)
            if record is None:
                continue  # reported as an undefined asset by validation
            destination = out / 'assets' / f'{final}.png'
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.is_file() or checks.digest(destination) != record['sha256']:
                shutil.copyfile(record['crop'], destination)
            page = pages[(record['source'], record['page'])]
            scale_x = page['size_pt'][0] / page['size_px'][0]
            scale_y = page['size_pt'][1] / page['size_px'][1]
            x0, y0, x1, y1 = record['bbox']
            assets[final] = {'path': f'assets/{final}.png', 'kind': 'image', 'page': record['page'],
                             'bbox': [round(x0 * scale_x, 3), round(y0 * scale_y, 3),
                                      round(x1 * scale_x, 3), round(y1 * scale_y, 3)],
                             'sha256': checks.digest(destination)}
        return assets

    def write_queue_page(self, task, units, states, notes):
        """Static page for a human: each held unit's crops next to its JSON."""
        path = self.queue_dir / (re.sub(r'[^\w-]+', '_', task['entry_key']).strip('_') + '.html')
        path.parent.mkdir(parents=True, exist_ok=True)

        def image(file):
            return f'<img src="{html.escape(os.path.relpath(file, path.parent).replace(os.sep, "/"))}">'

        body = [f'<h1>{html.escape(task["entry_key"])}</h1>',
                '<ul>' + ''.join(f'<li>{html.escape(n)}</li>' for n in notes) + '</ul>']
        for unit in units:
            state = states[unit['id']]
            if state['status'] == 'passed':
                continue
            crops = [r['crop'] for r in unit['regions'] + unit['answer_regions']]
            crops += [c['crop'] for c in unit['candidates'] + unit.get('new_assets', [])]
            body.append(
                f'<section><h2>{unit["id"]} {html.escape(str(unit.get("label", unit["kind"])))}'
                f'（{state["status"]}）</h2><ul>'
                + ''.join(f'<li>{html.escape(str(i))}</li>' for i in state.get('issues', []))
                + '</ul><div class="row"><div>' + ''.join(image(c) for c in crops) + '</div><pre>'
                + html.escape(json.dumps(state['value'], ensure_ascii=False, indent=2)) + '</pre></div></section>')
        page = ('<!doctype html><meta charset="utf-8"><title>待人工处理</title><style>'
                'body{font-family:sans-serif;margin:16px}.row{display:flex;gap:16px}.row>div{flex:1}'
                'img{max-width:100%;border:1px solid #ccc;margin-bottom:8px}pre{flex:1;white-space:pre-wrap;'
                'background:#f6f6f6;padding:8px}</style>' + ''.join(body))
        paper_io.atomic_write(path, page)
        return path


def read_review(value):
    """(decision, issues, ops); anything unclear is never read as acceptance."""
    value = value if isinstance(value, dict) else {}
    decision = str(value.get('verdict', '')).strip().lower()
    issues = [i for i in value.get('issues') or [] if isinstance(i, dict)] if isinstance(value.get('issues'), list) else []
    ops = value.get('ops') if isinstance(value.get('ops'), list) else []
    if decision not in ('accept', 'reject', 'blocked'):
        decision = 'unknown'
    if decision == 'accept' and ops:
        decision = 'reject'
    elif decision == 'accept' and issues:
        decision = 'unknown'
    return decision, issues, ops


def describe(issue):
    return '；'.join(f'{k}={v}' for k, v in issue.items() if isinstance(v, (str, int, float)))[:500]


def unit_record(unit, state):
    record = {'kind': unit['kind']}
    if unit.get('label'):
        record['label'] = unit['label']
    record.update(status=state['status'], rounds=state.get('rounds', 0))
    for name in ('tier', 'risk', 'review_model', 'audit'):
        if state.get(name) is not None:
            record[name] = state[name]
    if state.get('reasons'):
        record['risk_reasons'] = state['reasons']
    if state.get('issues'):
        record['issues'] = [str(i) for i in state['issues']]
    return record
