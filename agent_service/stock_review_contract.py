"""Wire constants and artifact validation for advisory stock reviews."""
import json
import re


PROFILE = "stock.research-review.v1"
INPUT_SCHEMA = "stock-research-review-input.v1"
OUTPUT_SCHEMA = "stock-research-review.v1"
MAX_INPUT_BYTES = 128 * 1024
MAX_OUTPUT_BYTES = 32 * 1024
MAX_SOURCES = 128
MAX_MODEL_CALLS = 4
TIMEOUT_SECONDS = 300
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_CODE = re.compile(r"[0-9]{6}\.(?:SH|SZ)\Z")
INPUT_NAME = "review-input.json"
OUTPUT_NAME = "output.json"


def _text(value, label, maximum=256):
    if type(value) is not str or not value.strip() or len(value) > maximum:
        raise ValueError(f"Invalid {label}")
    if any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise ValueError(f"Invalid {label}")
    return value


def _hash(value):
    if type(value) is not str or not _HASH.fullmatch(value):
        raise ValueError("Invalid SHA-256")
    return value


def _strict_json(content):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON property")
            result[key] = value
        return result
    def invalid(value):
        raise ValueError("Nonfinite JSON value")
    try:
        return json.loads(content.decode("utf-8"), object_pairs_hook=pairs, parse_constant=invalid)
    except (UnicodeError, RecursionError) as exc:
        raise ValueError("Invalid review JSON") from exc


def validate_review_output(content, context):
    if type(content) is not bytes or not 1 <= len(content) <= MAX_OUTPUT_BYTES:
        raise ValueError("Review artifact exceeds byte bounds")
    result = _strict_json(content)
    if type(result) is not dict or set(result) != {"schema_version", "run_id", "snapshot_id", "code", "findings", "conclusion"}:
        raise ValueError("Review output has unexpected fields")
    if result["schema_version"] != OUTPUT_SCHEMA:
        raise ValueError("Wrong review output schema")
    for key in ("run_id", "snapshot_id", "code"):
        _text(result[key], key, {"run_id": 128, "snapshot_id": 256, "code": 9}[key])
        if result[key] != context[key]:
            raise ValueError("Review output references a different input")
    _text(result["conclusion"], "conclusion", 2000)
    findings = result["findings"]
    if type(findings) is not list or len(findings) > 20:
        raise ValueError("At most twenty findings are allowed")
    for finding in findings:
        if type(finding) is not dict or set(finding) != {"kind", "summary", "source_ids"}:
            raise ValueError("Invalid review finding fields")
        if type(finding["kind"]) is not str or finding["kind"] not in {"evidence", "counterpoint", "gap"}:
            raise ValueError("Invalid finding kind")
        _text(finding["summary"], "summary", 1000)
        refs = finding["source_ids"]
        if (type(refs) is not list or len(refs) > 20 or any(type(ref) is not str for ref in refs)
                or len(set(refs)) != len(refs) or not set(refs) <= set(context["source_allowlist"])):
            raise ValueError("Finding cites sources outside the frozen input")
        if finding["kind"] != "gap" and not refs:
            raise ValueError("Evidence and counterpoints require source references")
    return result
