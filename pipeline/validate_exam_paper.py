"""Validate an exam paper (v1 paper.json or v2 directory) and its local references.

jsonschema is imported only when a schema check actually runs, so the semantic
checks and the v2 layout checks are usable from standard-library-only code.
"""

import argparse
import hashlib
import importlib.util
import json
import re
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
DOCS = HERE / 'docs'
V1_SCHEMA = DOCS / 'question-json-v1.schema.json'
V2_SCHEMA = DOCS / 'question-json-v2.schema.json'


def _load_io():
    spec = importlib.util.spec_from_file_location('gaokao_paper_io', HERE / 'paper_io.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


paper_io = _load_io()
_VALIDATORS = {}


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def content_assets(value):
    found = []
    if isinstance(value, list):
        for block in value:
            found.extend(content_assets(block))
    elif isinstance(value, dict):
        if "asset" in value:
            found.append(value["asset"])
        elif "table" in value:
            table = value["table"]
            found.extend(content_assets(table.get("header", [])))
            found.extend(content_assets(table.get("rows", [])))
        else:
            for nested in value.values():
                found.extend(content_assets(nested))
    return found


def schema_validator(schema_path, definition=None):
    """Compiled validator for a schema file, or for one of its $defs."""
    key = (str(schema_path), definition)
    if key not in _VALIDATORS:
        from jsonschema import Draft202012Validator
        schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
        if definition:
            schema = {"$schema": schema["$schema"], "$defs": schema["$defs"], "$ref": f"#/$defs/{definition}"}
        _VALIDATORS[key] = Draft202012Validator(schema)
    return _VALIDATORS[key]


def schema_errors(validator, value, label):
    return [f"schema {label}{'/' if label else ''}{'/'.join(str(p) for p in error.absolute_path)}: {error.message}"
            for error in validator.iter_errors(value)]


def check_semantics(data, base):
    """Checks on the v1-shaped dict that JSON Schema cannot express. Returns (errors, stats)."""
    errors = []
    # copy-NN only tells apart same-named downloads of one catalog entry; it is not part of a paper's identity.
    paper = data.get("paper") or {}
    for field in ("id", "variant"):
        if re.search(r"copy-\d+", str(paper.get(field) or "")):
            errors.append(f"paper.{field}: must not carry the raw file's copy-NN suffix")

    def check_file(relative, expected_hash, label):
        if not isinstance(relative, str) or not relative:
            errors.append(f"{label}: missing path")
            return
        path = Path(relative)
        if path.is_absolute() or "\\" in relative or PurePosixPath(relative).is_absolute():
            errors.append(f"{label}: path is not a POSIX relative path: {relative}")
            return
        resolved = (base / relative).resolve()
        if not resolved.is_file() or resolved.stat().st_size == 0:
            errors.append(f"{label}: missing or empty file: {relative}")
            return
        if expected_hash and sha256(resolved) != expected_hash:
            errors.append(f"{label}: SHA-256 mismatch: {relative}")

    source = data.get("source", {})
    check_file(source.get("file", ""), source.get("sha256"), "source")
    for index, answer in enumerate(source.get("answer_files", [])):
        check_file(answer.get("file", ""), answer.get("sha256"), f"answer_files[{index}]")

    assets = data.get("assets", {})
    for asset_id, asset in assets.items():
        check_file(asset.get("path", ""), asset.get("sha256"), f"asset {asset_id}")

    defined_materials = set(data.get("materials", {}))
    defined_options = set(data.get("option_sets", {}))
    used_assets = set(content_assets(data.get("materials", {})))
    used_assets.update(content_assets(data.get("option_sets", {})))
    for material_id, material in data.get("materials", {}).items():
        if material.get("needs_review") and not material.get("notes"):
            errors.append(f"materials/{material_id}: needs_review requires notes")
    leaf_count = 0

    def visit(nodes, siblings_label):
        nonlocal leaf_count
        ids = [node.get("id") for node in nodes]
        if len(ids) != len(set(ids)):
            errors.append(f"duplicate sibling question IDs at {siblings_label}")
        for node in nodes:
            node_label = f"{siblings_label}/{node.get('id', '?')}"
            for material_id in node.get("materials", []):
                if material_id not in defined_materials:
                    errors.append(f"{node_label}: undefined material {material_id}")
            option_set = node.get("option_set")
            if option_set and option_set not in defined_options:
                errors.append(f"{node_label}: undefined option_set {option_set}")
            for field in ("stem", "analysis"):
                used_assets.update(content_assets(node.get(field)))
            for option in node.get("options", []):
                used_assets.update(content_assets(option.get("content")))
            answer = node.get("answer")
            if answer:
                if answer.get("source") == "inferred":
                    errors.append(f"{node_label}: inferred answer is forbidden")
                used_assets.update(content_assets(answer.get("content")))
                for rubric in answer.get("rubric", []):
                    used_assets.update(content_assets(rubric.get("content")))
            if node.get("needs_review") and not node.get("notes"):
                errors.append(f"{node_label}: needs_review requires notes")
            parts = node.get("parts")
            if parts:
                visit(parts, node_label)
            else:
                leaf_count += 1

    visit(data.get("questions", []), "questions")
    for asset_id in sorted(used_assets - set(assets)):
        errors.append(f"undefined asset reference: {asset_id}")
    extraction = data.get("extraction", {})
    if extraction.get("status") == "needs_review" and not extraction.get("notes"):
        errors.append("extraction: needs_review requires notes")
    stats = {
        "top_level_questions": len(data.get("questions", [])),
        "leaf_questions": leaf_count,
        "materials": len(defined_materials),
        "assets": len(assets),
        "extraction_status": extraction.get("status"),
    }
    return errors, stats


def flagged_keys(value, path):
    """Paths where needs_review/notes still appear inside question content."""
    found = []
    if isinstance(value, dict):
        found += [f"{path}.{key}" for key in paper_io.FLAGS if key in value]
        for key, nested in value.items():
            if key not in paper_io.FLAGS:
                found += flagged_keys(nested, f"{path}.{key}")
    elif isinstance(value, list):
        for position, nested in enumerate(value):
            found += flagged_keys(nested, f"{path}[{position}]")
    return found


def check_v2(index, questions, log, schema=V2_SCHEMA, files=None):
    """Layout and schema checks on the three v2 parts, in memory.

    schema=None skips JSON Schema (for callers without jsonschema installed);
    files, when given, is the set of question file names present on disk.
    """
    errors = []
    paper_id = (index.get("paper") or {}).get("id")
    listed = index.get("questions", [])
    if len(listed) != len(set(listed)):
        errors.append("paper.json: duplicate question ids")
    for question_id in listed:
        question = questions.get(question_id)
        if question is None:
            errors.append(f"questions/{question_id}.json: missing")
            continue
        if question.get("id") != question_id:
            errors.append(f"questions/{question_id}.json: id is {question.get('id')!r}")
        if question.get("paper") != paper_id:
            errors.append(f"questions/{question_id}.json: paper is not {paper_id!r}")
        errors += [f"questions/{question_id}.json: processing field {p} belongs in log.json"
                   for p in flagged_keys(question, question_id)]
    for name in sorted((files or set()) - {f"{q}.json" for q in listed}):
        errors.append(f"questions/{name}: not listed in paper.json")
    for material_id, material in (index.get("materials") or {}).items():
        errors += [f"paper.json materials: processing field {p} belongs in log.json"
                   for p in flagged_keys(material, material_id)]
    if log.get("paper") != paper_id:
        errors.append("log.json: paper does not match paper.json")
    if schema is not None:
        errors += schema_errors(schema_validator(schema, "paperIndex"), index, "paper.json")
        for question_id, question in questions.items():
            errors += schema_errors(schema_validator(schema, "questionFile"), question, f"questions/{question_id}.json")
        errors += schema_errors(schema_validator(schema, "logFile"), log, "log.json")
    return errors


def validate_paper(paper, schema=None, validator=None):
    """Validate a v1 paper.json or a v2 directory; return a report.

    schema may name the v1 schema file; the v2 schema is looked up beside it.
    validator lets batch callers reuse a compiled v1 validator.
    """
    paper_path = paper_io.paper_path(paper).resolve()
    schema_path = Path(schema).resolve() if schema else V1_SCHEMA
    base = paper_path.parent
    errors = []
    raw = paper_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        errors.append("paper.json must not contain a UTF-8 BOM")
    head = json.loads(raw.decode("utf-8-sig"))
    if head.get("format") == paper_io.V2:
        for file in [base / "log.json"] + sorted((base / "questions").glob("*.json")):
            if file.is_file() and file.read_bytes().startswith(b"\xef\xbb\xbf"):
                errors.append(f"{file.relative_to(base).as_posix()} must not contain a UTF-8 BOM")
        try:
            index, questions, log = paper_io.read_dir(base)
            files = {file.name for file in (base / "questions").glob("*.json")}
            errors += check_v2(index, questions, log, schema_path.with_name(V2_SCHEMA.name), files)
            data = paper_io.join(index, questions, log)
        except (OSError, ValueError) as error:
            return {"paper": str(paper_path), "format": paper_io.V2, "valid": False,
                    "errors": errors + [f"layout: {error}"]}
    else:
        data = head
        if validator is None:
            validator = schema_validator(schema_path)
        errors += schema_errors(validator, data, "")
    semantic, stats = check_semantics(data, base)
    errors += semantic
    return {"paper": str(paper_path), "format": head.get("format"), "valid": not errors, "errors": errors, **stats}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("paper", type=Path, help="v1 paper.json, or a v2 paper directory / its paper.json")
    parser.add_argument("--schema", type=Path, help="v1 schema file (v2 schema is read from the same directory)")
    args = parser.parse_args()
    report = validate_paper(args.paper, args.schema)
    print(json.dumps(report, ensure_ascii=True, indent=2))
    raise SystemExit(0 if report["valid"] else 1)


if __name__ == "__main__":
    main()
