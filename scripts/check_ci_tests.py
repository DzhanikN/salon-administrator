"""Fail CI on skips, including a run without the PostgreSQL suites."""

import re
import sys
from pathlib import Path
from xml.etree import ElementTree

REQUIRED = {
    "test_reply_backfill",
    "test_hardening_round_trip",
    "test_registration_and_session_sql",
    "test_column_grants",
    "test_attempt_privileges[True]",
    "test_attempt_privileges[False]",
    "test_concurrent_budget[sms_platform]",
    "test_atomic_rollback",
    "test_registration_scope",
    "test_isolated_bots[telegram]",
    "test_isolated_bots[max]",
    "test_race_and_provider_errors",
    "test_platform_isolation",
    "test_last_place",
    "test_periods_and_revocation",
    "test_claim_only_one_visit",
    "test_account_visits_and_csrf",
    "test_manager_scope_and_replay",
    "test_staff_permissions",
    "test_invitation_and_reset",
    "test_atomic_replay_and_snapshot",
    "test_rollback_and_late_confirmation",
    "test_once_and_isolation",
    "test_ready_with_postgresql",
    "test_rls_read_update_and_no_context",
    "test_confirm_atomic_replay_and_hashes",
    "test_catalog_rls_and_foreign_keys",
    "test_calendar_rls_and_links",
    "test_dst_gap_fold_and_elapsed_duration",
}


def report_warnings(log: Path) -> None:
    # Не переносим в публичные аннотации произвольный текст из журнала.
    pattern = re.compile(r"([\w./-]+\.py:\d+): (\w*Warning):")
    for line in log.read_text(encoding="utf-8").splitlines():
        match = pattern.search(line.strip().replace("\\", "/"))
        if match:
            location = match[1].split("site-packages/")[-1]
            print(f"::warning title=pytest::{match[2]} in {location}")


def main(path: str) -> None:
    report = ElementTree.parse(path)
    cases = report.findall(".//testcase")
    skipped = [case.attrib["name"] for case in cases if case.find("skipped") is not None]
    missing = REQUIRED - {case.attrib["name"] for case in cases}
    if skipped or missing:
        sys.exit(f"Skipped tests: {skipped}. Missing PostgreSQL checks: {sorted(missing)}")
    print(f"Checked {len(cases)} tests. PostgreSQL suites present, zero skips.")


if __name__ == "__main__":
    if len(sys.argv) > 2:
        report_warnings(Path(sys.argv[2]))
    main(sys.argv[1])
