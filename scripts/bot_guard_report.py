"""Возраст незавершённых вызовов ботов. Только для владельца схемы."""
import argparse
import json
import sys

from sqlalchemy import text

from app.core.database import build_engine
from app.core.migration_config import migration_settings


def report(engine, stale_seconds=300):
    if stale_seconds < 1:
        raise ValueError("Invalid threshold")
    # bot_begin добавляет старт в конец окна. Пока until бесконечен,
    # bot_slot не меняет starts. Отдельно исключаем известные паузы.
    with engine.begin() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        rows = db.execute(text("""
            SELECT left(encode(sha256(convert_to(bucket,'UTF8')), 'hex'), 16) AS ref,
                   CASE WHEN isfinite(started) AND started <= statement_timestamp()
                        THEN floor(extract(epoch FROM statement_timestamp()-started))::bigint
                   END AS age_seconds
            FROM (
                SELECT bucket, starts[array_upper(starts,1)] AS started
                FROM public.bot_rate
                WHERE until='infinity' AND ticket IS NOT NULL AND resume_after IS NULL
            ) guards
            ORDER BY age_seconds DESC NULLS FIRST, ref
        """)).mappings().all()
    ages = [row.age_seconds for row in rows if row.age_seconds is not None]
    return {
        "threshold_seconds": stale_seconds,
        "stale": sum(age >= stale_seconds for age in ages),
        "unknown": len(rows) - len(ages),
        "oldest_seconds": max(ages, default=0),
        "review": [dict(row) for row in rows
                   if row.age_seconds is None or row.age_seconds >= stale_seconds],
    }


def metrics(result):
    return "\n".join(
        f"# TYPE salon_bot_guard_{key} gauge\nsalon_bot_guard_{key} {result[key]}"
        for key in ("stale", "unknown", "oldest_seconds")
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stale-seconds", type=int, default=300)
    parser.add_argument("--metrics", action="store_true")
    args = parser.parse_args()
    if args.stale_seconds < 1:
        parser.error("Порог должен быть положительным")
    try:
        engine = build_engine(migration_settings(), migration=True)
        try:
            result = report(engine, args.stale_seconds)
        finally:
            engine.dispose()
    except Exception:
        print("Не удалось проверить маркеры ботов", file=sys.stderr)
        return 2
    print(metrics(result) if args.metrics else json.dumps(result))
    return 0 if args.metrics else int(bool(result["review"]))


if __name__ == "__main__":
    raise SystemExit(main())
