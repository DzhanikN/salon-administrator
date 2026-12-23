"""Fail CI on skips, including a run without the PostgreSQL suites."""

import sys
from xml.etree import ElementTree

REQUIRED = {
    "test_ready_with_postgresql",
    "test_rls_read_update_and_no_context",
    "test_confirm_atomic_replay_and_hashes",
}


def main(path: str) -> None:
    report = ElementTree.parse(path)
    cases = report.findall(".//testcase")
    skipped = [case.attrib["name"] for case in cases if case.find("skipped") is not None]
    missing = REQUIRED - {case.attrib["name"] for case in cases}
    if skipped or missing:
        sys.exit(f"Skipped tests: {skipped}. Missing PostgreSQL checks: {sorted(missing)}")
    print(f"Checked {len(cases)} tests. PostgreSQL suites present, zero skips.")


if __name__ == "__main__":
    main(sys.argv[1])
