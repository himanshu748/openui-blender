#!/usr/bin/env python3
"""Run the OpenUI Lang 1.0 level-1 conformance fixtures.

Adapted from genui's fixture runner (MIT) so this repository can verify the exact
parser/runtime source vendored into the Blender addon.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "addon" / "openui_blender" / "vendor"))

from genui.lang import StreamParser, merge, parse, serialize, summarize  # noqa: E402
from genui.lang.rules import check_rules  # noqa: E402

OPTIONAL = ("state", "statements", "errorObjects")
STATEMENT_LINE = re.compile(r"^(\$?\w+)\s*=(?!=)")


def same(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) and a == b
    if isinstance(a, list) or isinstance(b, list):
        return (
            isinstance(a, list)
            and isinstance(b, list)
            and len(a) == len(b)
            and all(same(x, y) for x, y in zip(a, b))
        )
    if isinstance(a, dict) or isinstance(b, dict):
        return (
            isinstance(a, dict)
            and isinstance(b, dict)
            and a.keys() == b.keys()
            and all(same(a[k], b[k]) for k in a)
        )
    return a == b


def claims(expected: list[dict], actual: list[dict]) -> bool:
    pool = list(actual)
    for e in sorted(expected, key=lambda d: -len(d)):
        for i, a in enumerate(pool):
            if all(same(v, a.get(k)) for k, v in e.items()):
                del pool[i]
                break
        else:
            return False
    return True


def as_set(xs: list) -> list:
    return sorted(set(xs))


COMPARE = {
    "root": same,
    "errors": lambda w, g: len(w) == len(g) and claims(w, g),
    "unresolved": lambda w, g: as_set(w) == as_set(g),
    "orphans": lambda w, g: as_set(w) == as_set(g),
    "incomplete": same,
    "state": same,
    "statements": same,
    "errorObjects": claims,
}


def check(case_id: str, expected: dict, result, library, statements: list[str] | None = None) -> list[str]:
    actual = summarize(result)
    if statements is not None:
        actual["statements"] = statements
    diffs = []
    for key, ok in COMPARE.items():
        if key not in expected and key in OPTIONAL:
            continue
        if not ok(expected.get(key), actual.get(key)):
            diffs.append(f"{key}: expected {json.dumps(expected.get(key))}, got {json.dumps(actual.get(key))}")
    if "-roundtrip-" in case_id:
        tree = result.evaluate().root
        if tree is not None:
            text = serialize(tree, result.library)
            again = summarize(parse(text, library, functions()))["root"]
            if not same(again, expected["root"]):
                diffs.append(f"roundtrip: {text!r} parses to {json.dumps(again)}")
    return diffs


def functions() -> dict:
    return {"Upper": lambda args: str(args.get("text") or "").upper()}


def run_program(case_id: str, files: dict[str, str], library) -> list[str]:
    expected = json.loads(files["expected.json"])
    if "chunks.json" in files:
        chunks = json.loads(files["chunks.json"])
        sp = StreamParser(library, functions())
        for chunk in chunks:
            sp.feed(chunk)
        streamed = sp.end()
        return (
            [f"streamed {d}" for d in check(case_id, expected, streamed, library)]
            + [f"batch {d}" for d in check(case_id, expected, parse("".join(chunks), library, functions()), library)]
        )
    if "patch.oui" in files:
        merged = merge(files["input.oui"], files["patch.oui"])
        statements = [m.group(1) for line in merged.split("\n") if (m := STATEMENT_LINE.match(line))]
        return check(case_id, expected, parse(merged, library, functions()), library, statements)
    return check(case_id, expected, parse(files["input.oui"], library, functions()), library)


def run_validation(files: dict[str, str]) -> list[str]:
    diffs = []
    for i, case in enumerate(json.loads(files["validation.json"])["cases"]):
        error = check_rules(case["value"], case["rules"])
        if (error is None) != case["valid"]:
            diffs.append(f"case {i}: expected valid={case['valid']}, got error={error!r}")
    return diffs


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("fixtures", nargs="?", default=str(ROOT / "spec" / "fixtures" / "1.0"))
    args = parser.parse_args()
    fixtures = Path(args.fixtures)
    library = json.loads((fixtures / "library.json").read_text(encoding="utf-8"))
    cases = sorted(p for p in fixtures.glob("*/*") if p.is_dir())
    failures: dict[str, list[str]] = {}
    for case in cases:
        files = {f.name: f.read_text(encoding="utf-8") for f in case.iterdir() if f.is_file()}
        case_id = f"{case.parent.name}/{case.name}"
        try:
            diffs = run_validation(files) if "validation.json" in files else run_program(case_id, files, library)
        except Exception as exc:  # noqa: BLE001 - conformance harness must report, not crash
            diffs = [f"exception {type(exc).__name__}: {exc}"]
        if diffs:
            failures[case_id] = diffs

    print(json.dumps({"passed": len(cases) - len(failures), "failed": len(failures), "total": len(cases)}, indent=2))
    for case_id, diffs in failures.items():
        print(f"\n{case_id}")
        for diff in diffs[:4]:
            print(f"  {diff}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
