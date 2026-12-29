"""Time synthetic required-field validation. Run from the checkout with Python 3."""
import cProfile
import json
import pstats
import statistics
import sys
import time

from runtime_lifecycle_test import runtime_for

for size in (8, 32, 100):
    names = [f"field{i}" for i in range(size)]
    program = 'root = Form("profile", [' + ', '.join(names) + '])\n'
    program += ''.join(f'{name} = Input("{name}", "Label", "", {{ required: true }})\n' for name in names)
    runtime = runtime_for(program, {})
    expected = dict.fromkeys(names, "This field is required")
    profile = cProfile.Profile()
    assert profile.runcall(runtime.validate_form, "profile") == expected
    pstats.Stats(profile, stream=sys.stderr).sort_stats("cumulative").print_stats(8)
    samples = []
    for _ in range(11):
        start = time.perf_counter_ns()
        result = runtime.validate_form("profile")
        samples.append((time.perf_counter_ns() - start) / 1e6)
        assert list(result.items()) == list(expected.items())
        assert runtime.field_errors == {("profile", k): v for k, v in expected.items()}
    print(json.dumps(dict(fields=size, median_ms=statistics.median(samples), samples=samples)))
