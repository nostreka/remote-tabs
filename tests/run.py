# SPDX-License-Identifier: MPL-2.0
"""Run every test in parallel processes. Most of them wait for their own Firefox."""

import io
import os
import sys
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS), str(TESTS.parent)]


def units():
    """A class with a shared browser stays together. Other tests run on their own."""

    def cases(suite):
        for item in suite:
            yield from cases(item) if isinstance(item, unittest.TestSuite) else [item]

    found = {}
    for case in cases(unittest.defaultTestLoader.discover(str(TESTS))):
        kind = type(case)
        shared = kind.setUpClass.__func__ is not unittest.TestCase.setUpClass.__func__
        name = f"{kind.__module__}.{kind.__qualname__}" if shared else case.id()
        found[name] = found.get(name, 0) + 1
    return found


def run(name):
    out, start = io.StringIO(), time.monotonic()
    result = unittest.TextTestRunner(out, verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromName(name)
    )
    return result.testsRun, len(result.skipped), result.wasSuccessful(), out.getvalue(), time.monotonic() - start


def main():
    # Each worker drives a Firefox, which uses more than one core while a page loads.
    jobs = int(os.environ.get("JOBS") or max(1, min(8, (os.cpu_count() or 1) // 2)))
    names, start = units(), time.monotonic()
    ran = skipped = 0

    def report(name, result):
        count, skips, ok, output, seconds = result
        if count != names[name]:
            ok, output = False, output + f"Expected {names[name]} tests, ran {count}\n"
        print(f"{'ok' if ok else 'FAILED'} {name} {seconds:.1f}s", flush=True)
        if not ok:
            print(output, flush=True)
        return ok

    failed = []
    with ProcessPoolExecutor(jobs) as pool:
        # Settle keeps a viewer until the worker exits. Start it after the other browsers.
        order = sorted(names, key=lambda name: name.startswith("test_settle."))
        futures = {pool.submit(run, name): name for name in order}
        for future in as_completed(futures):
            result = future.result()
            ran, skipped = ran + result[0], skipped + result[1]
            if not report(futures[future], result):
                failed.append(futures[future])
    # Many tests have real time limits, which other browsers can use up. Only a test
    # that also fails alone fails the run.
    if failed:
        print(f"Running {len(failed)} failed again, one at a time", flush=True)
        failed = [name for name in failed if not report(name, run(name))]
    print(f"Ran {ran} tests in {time.monotonic() - start:.1f}s with {jobs} jobs, {skipped} skipped")
    if failed:
        print("FAILED: " + " ".join(sorted(failed)))
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
