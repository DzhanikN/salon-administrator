# Онлайн-запись для сферы услуг

Компания получает собственный поддомен, настраивает филиалы, услуги и графики. Клиент выбирает время и подтверждает контакт без обязательной регистрации. Сотрудники управляют визитами, а администратор платформы управляет тарифами и подписками. Клиент платит за услугу при посещении.

**Состояние проекта** — реализованы проверки состояния, публичный профиль по поддомену, регистрация с подтверждением email, вход и восстановление доступа владельца, настройки компании и пробный период. Текущая миграция `0003`. Реальная доставка писем, оплата подписки, управление сотрудниками, боты и запись клиентов не подключены.

Модульный монолит на Python и FastAPI использует SQLAlchemy, PostgreSQL, Alembic и pytest. В `app/core` находятся настройки, проверка доменов и подключение к БД. Реестр и профиль принадлежат `app/modules/companies`. Точка входа — `app/main.py`.

## Локальный запуск

Нужны Python 3.10 или новее и Docker с Compose v2 либо отдельная тестовая PostgreSQL 16. Команды для PowerShell выполняются из корня проекта.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env -ErrorAction Stop -Confirm
```

В локальном `.env` задайте случайный непустой `POSTGRES_PASSWORD` для рабочей роли `salon_app` и явно выберите `APP_ENV=development`. Если файл уже есть, пропустите копирование и обновите `APP_ENV`, `POSTGRES_USER` и `BASE_DOMAIN` по образцу. Пароль миграций должен отличаться от рабочего. Передавайте его только через переменную процесса `MIGRATION_PASSWORD` в терминале миграций. Для одноразовой БД сгенерируйте его следующей командой.

```powershell
$env:MIGRATION_PASSWORD = python -c "import secrets; print(secrets.token_urlsafe(32))"
docker compose up -d --wait test-db
.\.venv\Scripts\python.exe -m alembic upgrade head
```

В отдельном терминале без пароля миграций запустите приложение.

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

Compose создаёт одноразовую БД `salon_test` на `127.0.0.1:55432` и роль `salon_app`. После остановки содержимое tmpfs теряется. После повторного запуска примените миграции заново. `salon_migrator` — администратор отдельного тестового экземпляра.

Для отдельной PostgreSQL используйте пустую тестовую БД с суффиксом `_test`. До миграции администратор однократно запускает `psql -f scripts/init-test-db.sql` с переменной процесса `APP_PASSWORD`, равной `POSTGRES_PASSWORD` из `.env`. Укажите адрес, порт и БД в `.env`, а в терминале миграций задайте `MIGRATION_USER` (по умолчанию `salon_migrator`) и `MIGRATION_PASSWORD` для владельца схемы с правом создавать таблицы и функции. Пропустите команды Docker и генерацию временного пароля. Не выдавайте `salon_app` членство в других ролях или владение таблицами.

На Linux и macOS замените путь к Python на `.venv/bin/python`, а для первого копирования используйте `cp -n .env.example .env`.

## Публичный профиль

`BASE_DOMAIN` задаётся без схемы, порта и завершающей точки. По умолчанию это `salon.test`. Пример запроса для поддомена `alpha`

```powershell
curl.exe -H "Host: alpha.salon.test" http://127.0.0.1:8000/api/v1/public/profile
```

Пустая БД вернёт 404. Тестовые Alpha и Beta создаются только на время тестов. Принимается одна ASCII-метка перед базовым доменом. Регистр не учитывается. Служебные имена перечислены в [domains.py](app/core/domains.py) и закреплены ограничением миграции. Смена списка требует новой миграции.

Компания определяется по единственному `Host`. `Forwarded`, `X-Forwarded-Host` и переданный клиентом `company_id` не выбирают компанию. На внешнем прокси проверяйте допустимые имена и передавайте исходный проверенный Host. Любой посетитель может запросить публичный профиль другой компании, явно выбрав её допустимый домен. Host не удостоверяет личность.

## Регистрация и вход владельца

После обновления проекта переустановите зависимости и выполните `alembic upgrade head` в окружении миграций. Для проверки полного сценария с тестовым почтовым ящиком в том же терминале запустите

```powershell
$env:RUN_POSTGRES_TESTS = "1"
.\.venv\Scripts\python.exe -m pytest -v tests/test_owner.py
Remove-Item Env:RUN_POSTGRES_TESTS
```

1. На `register.salon.test` проверить имя через GET `/api/v1/registration/subdomains/{slug}` и запросить письмо через POST `/api/v1/registration/challenges`.
2. Завершить регистрацию через POST `/api/v1/companies` с UUID в `Idempotency-Key`, токеном из письма, новым паролем, именем, поддоменом и часовой зоной. До подтверждения имя не резервируется.
3. На `<slug>.salon.test` войти через POST `/api/v1/auth/sessions` с email и паролем. На GET `/api/v1/me` и GET или PATCH `/api/v1/business/profile` передавать Bearer-токен. Выход — DELETE `/api/v1/auth/sessions/current`.
4. Для восстановления запросить письмо через POST `/api/v1/auth/password-resets` и задать новый пароль через POST `/api/v1/auth/password-resets/confirm`. Все старые сессии отзываются.

`TestMailbox` разрешён только при явном `APP_ENV=development` или `APP_ENV=test`. Без переменной используется `production`. В этом режиме запуск останавливается с ошибкой, если адаптер отсутствует или передан `TestMailbox`. Неизвестный режим отклоняется при проверке конфигурации.

Реальная отправка не подключена. Тестовые письма остаются в памяти процесса. Токены не выводятся в журнал или через служебный API. Для ручной проверки логики внутри одного процесса используйте пример [тестов регистрации](tests/test_owner.py) с `create_app(..., mail=...)`. Завершить регистрацию через один только Swagger UI без доступа к тестовому ящику нельзя. Контракт и сроки приведены в [API.md](docs/API.md).

Пробный период начинается после подтверждения. Первоначальный тариф `default` даёт 30 суток. Для новой версии тарифа роль миграций задаёт `code` и `trial_days` в `plan_version`. Выбор производится полем `plan` при регистрации. Срок действующей пробы не меняется задним числом.

## Проверки

Откройте [Swagger UI](http://127.0.0.1:8000/docs) или [OpenAPI](http://127.0.0.1:8000/openapi.json). Технические маршруты не требуют поддомена и авторизации.

| GET | Ожидаемый результат |
| --- | --- |
| [/health/live](http://127.0.0.1:8000/health/live) | 200 и `{"status":"ok"}` независимо от БД |
| [/health/ready](http://127.0.0.1:8000/health/ready) | После успешного `SELECT 1` — 200 и `{"status":"ok"}`. При отказе БД — 503 и `{"status":"unavailable"}` |

В терминале миграций с `MIGRATION_PASSWORD` выполните проверки. Для интеграционных тестов нужна выделенная БД с применёнными миграциями и свободными именами `alpha`, `beta` и `empty`. Тесты обращаются к профилям через рабочую роль. Роль миграций подготавливает и удаляет фикстуры. Uvicorn тестам не требуется.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
$env:RUN_POSTGRES_TESTS = "1"
.\.venv\Scripts\python.exe -m pytest -q
Remove-Item Env:RUN_POSTGRES_TESTS
.\.venv\Scripts\python.exe -m alembic check
```

В Bash используйте `RUN_POSTGRES_TESTS=1 .venv/bin/python -m pytest -q` при экспортированном `MIGRATION_PASSWORD`. Без флага проверки PostgreSQL пропускаются. Для остановки приложения нажмите Ctrl+C. В терминале миграций остановите БД командой `docker compose down`, затем удалите переменную `Remove-Item Env:MIGRATION_PASSWORD`.

## Автоматические проверки

[Backend CI](.github/workflows/ci.yml) запускается при каждом `push` и `pull_request` на Ubuntu с Python 3.12. Задание устанавливает зависимости из `requirements-dev.txt`, выполняет `pip check` и поднимает чистый контейнер PostgreSQL 16. Для ролей миграций и приложения генерируются отдельные временные пароли. Используются только тестовые данные. Развёртывания нет.

После создания роли `salon_app` CI выполняет `alembic upgrade head`, `alembic current`, `alembic check` и полный pytest с `RUN_POSTGRES_TESTS=1`. Ошибка теста, любой пропуск или отсутствие контрольных тестов готовности БД, RLS и регистрации завершают проверку ошибкой. При переименовании этих тестов обновите [проверку JUnit](scripts/check_ci_tests.py).

Для локального повтора на подготовленной тестовой БД в терминале миграций выполните

```powershell
$env:APP_ENV = "test"
$env:RUN_POSTGRES_TESTS = "1"
$report = Join-Path $env:TEMP "salon-pytest.xml"
.\.venv\Scripts\python.exe -m pytest -ra --junitxml=$report
if ($LASTEXITCODE -eq 0) { .\.venv\Scripts\python.exe scripts/check_ci_tests.py $report }
Remove-Item Env:RUN_POSTGRES_TESTS, Env:APP_ENV
```

## Проектная документация

| Документ | Что в нём искать |
| --- | --- |
| [Требования](docs/SPEC.md) | Границы продукта, роли, решения и вопросы |
| [Архитектура](docs/ARCHITECTURE.md) | Модули, модель данных, транзакции и эксплуатация |
| [Контракт API](docs/API.md) | Будущие маршруты, права, ошибки и повторы |
| [План](docs/PLAN.md) | Порядок реализации и критерии выпуска |
| [Проверки](docs/TEST_PLAN.md) | Сценарии приёмки и проверки гонок |
| [Правила агента](AGENTS.md) | Правила дальнейших изменений |

Статусы решений определены в [SPEC](docs/SPEC.md). Первая рабочая версия охватывает путь от регистрации компании до завершения визита через API. Оба бота входят в полный объём продукта.
