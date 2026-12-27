"""Сохранение и проверка версии OpenAPI без запуска приложения и подключения к БД."""

import argparse
import json
from pathlib import Path

from app.main import app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Обновить файл контракта")
    args = parser.parse_args()
    path = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
    schema = app.openapi()
    if args.write:
        path.write_text(json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8", newline="\n")
    elif not path.exists() or json.loads(path.read_text(encoding="utf-8")) != schema:
        raise SystemExit("OpenAPI изменился. Выполните python -m scripts.openapi --write и проверьте diff.")
    print(f"OpenAPI {app.version}, операций {sum(map(len, schema['paths'].values()))}")


if __name__ == "__main__":
    main()
