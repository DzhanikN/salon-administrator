# Интеграция фронтенда с Salon Administrator

Начните с [локальной демонстрации](#локальная-демонстрация) и пройдите [запись гостя](#запись-гостя-и-кабинет). Это описание экранов для отдельного проекта. Бэкенд отдаёт JSON. Описанные ниже названия страниц не задают URL интерфейса.

Источник маршрутов и схем — [OpenAPI 0.9.0](openapi.json), в запущенном приложении `GET /openapi.json` и `/docs`. Везде ниже прибавляйте к коротким путям **`/api/v1`**. Правила, зависящие от хоста, роли, тела и состояния визита, дополняют схему. См. [API](API.md), [права](PERMISSIONS.md) и [решения D1–D27](SPEC.md). В общей карте API есть предложения. Например, отдельных GET истории переходов визита и аудита компании в этой версии нет.

## Локальная демонстрация

Требуются Python от 3.10, зависимости из `requirements-dev.txt` и PostgreSQL 16. Команды для PowerShell выполняйте из корня в новом терминале. Следующий вариант использует Docker Compose v2, отдельный проект, порт и одноразовую БД в tmpfs. Используйте чистое окружение без производственного `.env`. Пароли генерируются только на этот запуск.

```powershell
python -m venv .venv
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install -r requirements-dev.txt
$env:APP_ENV = "test"
$env:BASE_DOMAIN = "salon.test"
$env:POSTGRES_HOST = "127.0.0.1"
$env:POSTGRES_PORT = "55439"
$env:POSTGRES_DB = "salon_demo_test"
$env:POSTGRES_USER = "salon_app"
$env:MIGRATION_USER = "salon_migrator"
$env:POSTGRES_PASSWORD = & $py -c "import secrets; print(secrets.token_urlsafe(32))"
$env:PLATFORM_PASSWORD = & $py -c "import secrets; print(secrets.token_urlsafe(32))"
$env:MIGRATION_PASSWORD = & $py -c "import secrets; print(secrets.token_urlsafe(32))"
docker compose -p salon-handoff up -d --wait test-db
if ($LASTEXITCODE) { throw "PostgreSQL не готова" }
& $py -m alembic upgrade head
if ($LASTEXITCODE) { throw "Проверьте миграции" }
Remove-Item Env:MIGRATION_PASSWORD, Env:PLATFORM_PASSWORD
& $py -m scripts.frontend_demo
```

Без Docker создайте отдельную пустую `salon_demo_test` на локальной PostgreSQL, подготовьте роли [по README](../README.md#локальный-запуск) и примените миграции с фактическим портом и паролями. На подготовленной БД в активном окружении команда одна — **`python -m scripts.frontend_demo`**.

[Сценарий](../scripts/frontend_demo.py) до подключения проверяет режим `test`, адрес `127.0.0.1`, имя БД, роль `salon_app` и базовый домен `salon.test`. В production запуск запрещён. Регистрация, приглашения, настройка и проверка идут через FastAPI TestClient с реальной БД. Процесс не открывает сетевой порт. Пароли случайные, адреса синтетические, доставки наружу нет. URL логотипов иллюстративные, файлы не размещаются. Дата в выводе — следующий понедельник в зоне филиала. Смены действуют с этого дня ещё 35 дней включительно.

| Хост | Пн–Пт / Сб–Вс | Услуга и местные часы | Результат в первом филиале |
| --- | --- | --- | --- |
| `mint.salon.test` · Мята | Сад / Сад 2 | Мира, стрижка 45 мин, 09–15, Москва | 22 старта, 125000 коп., `confirmed → confirmed → cancelled`, версия 3 |
| `iris.salon.test` · Ирис | Парк / Парк 2 | Яна, укладка 60 мин, 12–19, Екатеринбург | 25 стартов, 210000 коп., `pending → confirmed → pending → cancelled`, версия 4 |

На выходных во втором филиале действует базовая цена на 25000 коп. выше. В конце ждите `OK: replay, conflict 409, stale ETag 412, CSRF/roles 403, isolation 401/404` и код выхода 0. Сценарий проверяет повтор без дубля, отказ при занятом времени, привязку, права менеджера и мастера, чужие Bearer, cookie, идентификаторы и освобождение времени. Записи остаются в БД. При занятом имени сценарий остановится до регистрации. Для нового прогона создайте чистый стенд. Не запускайте общий pytest в демобазе.

Чтобы посмотреть публичные ответы по HTTP, запустите в том же окружении `& $py -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers`. В другом терминале выполните

```powershell
curl.exe --noproxy "*" --resolve mint.salon.test:8000:127.0.0.1 http://mint.salon.test:8000/api/v1/public/profile
curl.exe --noproxy "*" --resolve iris.salon.test:8000:127.0.0.1 http://iris.salon.test:8000/api/v1/public/branches
```

Для браузера направьте тестовые имена на `127.0.0.1` через локальный DNS или hosts. После проверки остановите Uvicorn через Ctrl+C. Для удаления **только одноразового Compose-стенда** выполните в этом терминале команды ниже. Compose требует переменные при разборе файла даже для down.

```powershell
$env:MIGRATION_PASSWORD = & $py -c "import secrets; print(secrets.token_urlsafe(32))"
$env:PLATFORM_PASSWORD = & $py -c "import secrets; print(secrets.token_urlsafe(32))"
docker compose -p salon-handoff down
Remove-Item Env:MIGRATION_PASSWORD, Env:PLATFORM_PASSWORD, Env:POSTGRES_PASSWORD
```

### Как проверяется OTP

Внутри одного `with TestClient(create_app(config, mail=TestMailbox()))` регистрация и приглашения используют `app.state.mail`. Код контакта получает штатный `TestChannel` после фиксации транзакции. Метод `API.otp` в демо сверяет UUID полученного сообщения и возвращает данные **внутри процесса** следующему POST. Для примера ниже `http` — этот TestClient, `ticket` — JSON ответа 202, `channel` — `email` или `sms`.

```python
message = http.app.state.guest_channels[channel].messages[-1]
assert ticket == {"challenge_id": str(message.challenge_id)}
answer = dict(ticket, code=message.code.get_secret_value())
```

Не печатайте `answer`. Для гостя добавьте `purpose="booking"`. Вход и привязка требуют разных выдач. В отдельном Uvicorn или Swagger нет доступа к памяти демонстрации. HTTP-ручки получения кодов нет. Для имитации SMS используйте [test_guest](../tests/test_guest.py) и [test_client_account](../tests/test_client_account.py) через `python -m pytest -q tests/test_guest.py tests/test_client_account.py` на [отдельной БД pytest](../README.md#проверки) с `RUN_POSTGRES_TESTS=1`. Фикстура временно задаёт квоты. Само демо использует email и не изменяет лимиты.

## Домены и сессии

На `https://mint.salon.test` витрина, кабинет, рабочие страницы и API должны иметь один origin. В браузере используйте относительные пути, например `/api/v1/public/profile`. На локальной разработке проксируйте `/api/v1` с того же хоста и порта, где открыт интерфейс. Передавайте единственный проверенный `Host` с исходным нестандартным портом и корректную схему. Браузер выставляет `Origin` сам. Не подставляйте `Host` из JavaScript. `company_id`, `Forwarded` и `X-Forwarded-Host` не выбирают компанию. Ключи кэша публичных ответов должны учитывать хост. При смене компании сбросьте локальное состояние.

Регистрация живёт на `register.salon.test`, управление SaaS на `platform.salon.test`. Открывайте их как отдельные страницы со своим origin. После регистрации переходите на поддомен компании для входа. `api.salon.test` предназначен для вебхуков ботов. Клиенту не нужны ключи провайдеров.

| Контекст | Что передавать | Срок |
| --- | --- | --- |
| Профиль, каталог, интервалы | Без авторизации | Нет сессии |
| Гость | `Authorization: Bearer <access_token>` из проверки контакта | 30 минут |
| Кабинет | Cookie, для изменений также `X-CSRF-Token` | 30 суток без продления |
| Владелец, администратор филиала, мастер | Свой Bearer из `POST /auth/sessions` | 12 часов |
| Администратор SaaS | Отдельный Bearer из `POST /platform/sessions` | 1 час |

Для JSON используйте `Content-Type: application/json`. Успех 204 означает пустое тело. Токены держите в памяти, не помещайте их в URL, аналитику, журналы и общий кэш. Для `/client/*` включите `credentials: "same-origin"`. На POST, PUT, DELETE нужен точный Origin, например `http://mint.salon.test:8000`. Запрос кода входа и вход обходятся без CSRF-токена. После входа изменения, в том числе выход, требуют единственный `X-CSRF-Token` из JSON сессии или `GET /client/me`. Cookie устанавливает сервер — `__Host-client`, Secure, HttpOnly, SameSite=Strict, Path=/, без Domain, Max-Age=2592000. В test/development используется `client_session` без Secure. Не читайте cookie из JS и не заменяйте её Bearer.

## Витрина и выбор времени

**1. Профиль.** `GET /public/profile` на `mint.salon.test` возвращает 200.

```json
{"name":"Мята","logo_url":"https://assets.example.org/mint.svg","primary_color":"#116B58","secondary_color":"#DDF5EA","public_email":null,"public_phone":null,"timezone":"Europe/Moscow"}
```

Покажите `name` как текст и подпись изображения. Используйте HTTPS-ссылку `logo_url` как источник изображения. Если ссылки нет или загрузка не удалась, оставьте название. `primary_color` задаёт акцент действий, `secondary_color` можно использовать для фона выбора. При `null` используйте стандартную палитру. Применяйте только `#RRGGBB`, проверьте контраст подписей. Отсутствующие публичные контакты скрывайте. 404 означает недоступную компанию, данные предыдущей витрины не показывайте.

**2. Каталог.** GET коллекции возвращает массив. Карточка каждого ресурса доступна по `GET /public/<ресурс>/{item_id}`. Фильтры необязательны и объединяются по И. Далее `B`, `S`, `M`, `V` и другие метки в угловых скобках заменяйте UUID из ответов. Даты иллюстративные, при повторе возьмите понедельник из демо.

| Страница | Запрос | Что выбрать |
| --- | --- | --- |
| Филиалы | `GET /public/branches`, фильтр `service_id` | `id` → B, `name`, `address`, `phone`, `email` и эффективная `timezone` |
| Услуги | `GET /public/services?branch_id=<B>`, также `staff_id` | `id` → S, `name`, `description`, `duration_minutes` |
| Мастера | `GET /public/staff?branch_id=<B>&service_id=<S>` | `id` → M, `name`, `description`, `branch_ids` |
| Цена | `GET /public/offerings?branch_id=<B>&service_id=<S>&staff_id=<M>` | Действующее назначение, при пустом списке вернитесь к выбору |

```json
[{"id":"<назначение>","branch_id":"<B>","service_id":"<S>","staff_id":"<M>","price_kopecks":125000,"currency":"RUB","duration_minutes":45}]
```

Показывайте цену назначения, включая ноль. 125000 копеек = 1 250,00 ₽. В обмене используйте целые копейки, для больших сумм учитывайте предел точности чисел JavaScript. При записи сервер фиксирует цену и длительность заново. В карточке визита берите их из ответа визита. **Оплата услуг только при посещении.**

**3. Время.** Все пять параметров обязательны. Передайте положительный диапазон до 31 × 24 часов в RFC 3339 со смещением или `Z`. Кодируйте плюс в query как `%2B`. Пример для окна в 45 минут с одним стартом

```http
GET /api/v1/public/slots?branch_id=<B>&staff_id=<M>&service_id=<S>&starts_at=2030-01-07T09:00:00%2B03:00&ends_at=2030-01-07T09:45:00%2B03:00
```

```json
[{"starts_at":"2030-01-07T09:00:00+03:00","ends_at":"2030-01-07T09:45:00+03:00","timezone":"Europe/Moscow"}]
```

Используйте зону IANA филиала для границ дня и отображения. Например, `06:00Z` для этого визита — 09:00 в Москве. При повторяющихся часах показывайте смещение. Шаг 15 минут по умолчанию не округляет длительность. Возвращаются только целые свободные интервалы. `[]` означает отсутствие времени, 404 — недоступную комбинацию. Просмотр слота не резервирует его.

## Запись гостя и кабинет

**4. Подтвердите контакт гостя.** `POST /auth/challenges` принимает `{"purpose":"booking","email":"visitor@example.org"}`. Для SMS вместо email передайте `phone` в формате «+» и 8–15 цифр, первая ненулевая. Нужен ровно один канал. Ответ 202 `{"challenge_id":"<C>"}` означает принятие запроса. Для `POST /auth/verifications` отправьте

```json
{"challenge_id":"<C>","purpose":"booking","code":"<введённый код>"}
```

Ответ 200 — `{"access_token":"<гостевой токен>","token_type":"bearer","expires_at":"2030-01-03T08:30:00Z"}`. Код храните как строку из шести цифр с ведущими нулями. Срок 5 минут, новая выдача для того же контакта и цели заменяет предыдущую. После пятой ошибки доступ к проверке закрывается. Для входа в кабинет и присоединения визита действуют отдельные коды с теми же сроками. Ошибки и ограничения описаны [ниже](#ошибки-и-повторы).

**5. Создайте визит.** Возьмите `starts_at` из выбранного интервала, идентификаторы из назначения. `client_name` при онлайн-записи необязательно. На каждое новое намерение генерируйте UUID ключа один раз до отправки.

```http
POST /api/v1/appointments
Authorization: Bearer <гостевой токен>
Content-Type: application/json
Idempotency-Key: <новый UUID>

{"branch_id":"<B>","staff_id":"<M>","service_id":"<S>","starts_at":"2030-01-07T09:00:00+03:00","client_name":"Демо"}
```

Пример ответа при автоматическом подтверждении

```http
HTTP/1.1 201 Created
Location: /api/v1/appointments/<V>
ETag: "1"
Content-Type: application/json

{"id":"<V>","source":"online","branch_id":"<B>","staff_id":"<M>","service_id":"<S>","starts_at":"2030-01-07T06:00:00Z","ends_at":"2030-01-07T06:45:00Z","created_at":"2030-01-03T08:05:00Z","confirmation_deadline":null,"status":"confirmed","version":1,"duration_minutes":45,"price_kopecks":125000,"currency":"RUB"}
```

Сохраните ID и Location. У гостя есть `GET /appointments/{visit_id}` и POST с суффиксами `/reschedule` и `/cancel`. Списка гостевых визитов нет. После истечения Bearer снова подтвердите тот же контакт и используйте ID. Не передавайте цену, контакт, статус или `company_id` в онлайн-записи.

**6. Откройте кабинет на том же поддомене.** Для `POST /client/challenges` передайте `{"email":"visitor@example.org"}` без `purpose`, получите 202 и новый `challenge_id`. Затем `POST /client/sessions` с `{"challenge_id":"<новый UUID проверки>","code":"<код входа>"}` вернёт 200, Set-Cookie и `{"expires_at":"2030-02-02T08:10:00Z","csrf_token":"<токен сессии>"}`. Первый вход создаёт кабинет. `GET /client/me` возвращает также `contact` и `registered_at`.

До привязки `GET /client/appointments?period=future&limit=20&offset=0` для нового кабинета вернёт `{"items":[],"next_offset":null}`, даже если контакт совпал. Отправьте с cookie, Origin и CSRF

1. `POST /client/appointments/{visit_id}/claim/challenges` без тела → 202 с новым `challenge_id`. Доступен только собственный гостевой визит по тому же контакту.
2. `POST /client/appointments/{visit_id}/claim` с `{"challenge_id":"<UUID привязки>","code":"<код привязки>"}` → 204. Привязан один визит. Теперь гостевой GET даёт 404. При потере ответа проверьте карточку кабинета.
3. `GET /client/appointments/{visit_id}` → 200 с карточкой и ETag. Для списка `period=future` по умолчанию сортирует по началу от ближайшего, `past` — от последнего прошедшего. Граница по старту, включены все статусы. `limit` 1–100, по умолчанию 20. Начните с `offset=0`, продолжайте по `next_offset` до `null`.

Уже вошедший клиент может сразу вызвать `POST /client/appointments` с телом шага 5, cookie, Origin, CSRF и новым `Idempotency-Key`. Визит сразу попадает в кабинет. Гостевой код и привязка в этом случае не нужны.

**7. Перенесите, затем отмените.** Обновите интервалы на той же тройке, выберите другой свободный старт. Возьмите ETag карточки целиком с двойными кавычками. Браузер подставит cookie и Origin.

```http
POST /api/v1/client/appointments/<V>/reschedule
Origin: http://mint.salon.test:8000
X-CSRF-Token: <токен сессии>
Idempotency-Key: <новый UUID переноса>
If-Match: "1"
Content-Type: application/json

{"starts_at":"2030-01-07T10:00:00+03:00"}
```

Ответ 200 содержит ту же карточку с обновлённым временем, `version=2` и заголовком `ETag: "2"`. Сохраняются ID, клиент, филиал, мастер, услуга, цена и длительность. При неудаче исходный визит сохраняется с учётом правил истечения. Для проверки конфликта отправьте отмену со старой версией и отдельным ключом, получите 412 и перечитайте карточку. После подтверждения пользователя выполните запрос без тела

```http
POST /api/v1/client/appointments/<V>/cancel
Origin: http://mint.salon.test:8000
X-CSRF-Token: <токен сессии>
Idempotency-Key: <новый UUID отмены>
If-Match: "2"
```

Результат 200, `status=cancelled`, `version=3`, `ETag: "3"`. Проверьте освободившийся интервал. В ручном режиме после подтверждения сотрудником номера версий будут другими. Не вычисляйте ETag на клиенте.

**8. Настройки и выход.** `GET /client/notifications` возвращает `available` и `selected` с полями `channel`, `binding`. Для `PUT /client/notifications` передайте, например, `{"channel":"telegram","binding":"<UUID из available>"}`. Канал `max` тоже поддержан. При нескольких привязках обязателен выбор конкретной. `{"channel":null}` отключает доставку, `409 binding_required` требует обновить список. Первичная привязка происходит [в боте](BOT_FLOW.md). `DELETE /client/messengers/{channel}` отзывает все привязки данного канала в компании. `DELETE /client/sessions/current` отзывает только текущую cookie. Оба DELETE возвращают 204.

## Статусы и сроки визита

| Статус | Что показать и какие действия доступны |
| --- | --- |
| `pending` | Ожидание подтверждения. Покажите `confirmation_deadline` в зоне филиала. Резерв действует строго до более раннего из начала или двух часов с создания либо переноса. Владелец или менеджер может подтвердить до границы |
| `confirmed` | Подтверждён. У ожидающего и подтверждённого визита возможны отмена и перенос в пределах сроков. После переноса в ручном режиме снова `pending` с новым сроком, в автоматическом — `confirmed` |
| `expired` | Резерв истёк, интервал освобождён. GET учитывает истечение даже до фоновой обработки. Для новой записи нужен новый визит |
| `cancelled` | Отменён. Интервал освобождён. Повтор отмены с актуальной версией не создаёт второго перехода |
| `completed`, `no_show` | Завершён или неявка. Оба исхода доступны из `confirmed` сотруднику с правом на визит, соответственно с момента окончания или начала |

Последние четыре статуса окончательные. Гость и клиент меняют визит строго до `starts_at − client_cutoff_minutes` текущего визита. По умолчанию это 120 минут, при нуле — строго до начала. Для визита на 15:00 с обычным сроком в 13:00 менять уже поздно. Владелец и менеджер могут отменить или перенести строго до начала. Часы БД определяют границы. Публичный профиль не возвращает настройку срока и режим подтверждения. Ориентируйтесь на статус и ответы сервера, обновляйте карточку по истечении таймера.

## Регистрация компании и вход персонала

На **`register.salon.test`** нет Bearer. Метка поддомена содержит 1–63 ASCII-символа, буквы, цифры и внутренние дефисы. Регистр не важен. Учитывайте [служебные имена](../app/core/domains.py).

1. `GET /registration/subdomains/mint` → 200 `{"available":true}` до создания компании. Проверка не резервирует имя.
2. `POST /registration/challenges` с `{"email":"owner-mint@example.org"}` → 202 `{"status":"accepted"}`. Срок последней ссылки 30 минут.
3. `POST /companies` с `Idempotency-Key: <UUID>` и телом ниже подтверждает email и создаёт компанию.

```json
{"token":"<из письма>","password":"<новый пароль>","slug":"mint","name":"Мята","timezone":"Europe/Moscow","plan":"default"}
```

Ответ 201

```json
{"company_id":"<UUID>","slug":"mint","trial_start":"2030-01-02T10:00:00Z","trial_end":"2030-02-01T10:00:00Z"}
```

`plan` можно опустить, начальная проба default составляет 30 суток. При `409 slug_taken` выберите свободное имя, пока токен действителен. После успеха возможен точный повтор в течение 24 часов с тем же ключом и паролем действующего владельца. Автоматического входа нет.

На **поддомене компании** используйте следующие страницы.

| Страница | Запрос и результат |
| --- | --- |
| Вход | `POST /auth/sessions` с `{"email":"owner-mint@example.org","password":"<пароль>"}` → 200 с `access_token`, `token_type=bearer`, `expires_at`. `401 invalid_credentials` при ошибке |
| Принятие приглашения | `POST /auth/invitations/accept` с `token` и новым `password` → 204. Ссылка действует 24 часа. Затем обычный вход |
| Восстановление | `POST /auth/password-resets` с `email` → 202 независимо от наличия участника. `POST /auth/password-resets/confirm` с `token` и новым `password` → 204 и отзыв всех его сессий. Срок ссылки 15 минут |
| Права и выход | `GET /me` с Bearer → 200. `DELETE /auth/sessions/current` с ним же → 204 |

Для регистрации, принятия приглашения и сброса новый пароль содержит 15–256 символов. Ссылки передают одноразовый токен во фрагменте `#register=…`, `#invite=…` или `#reset=…`. Прочитайте его локально, сразу уберите фрагмент из истории и передайте токен только в JSON нужного POST. Истёкший или использованный токен даёт `400 invalid_token`.

Пример `GET /me` для мастера

```json
{"id":"<участник>","company_id":"<компания>","email":"staff-mint@example.org","role":"staff","staff_id":"<M>","branch_ids":["<B>"]}
```

`id` участника и `staff_id` карточки мастера различаются. У менеджера `staff_id=null`, у владельца также `branch_ids=null` и есть `trial_start`, `trial_end`, `trial_active`. После смены прав перечитайте `/me`. Сервер заново проверяет доступ даже на повторах.

## Рабочие страницы компании

### Владелец · owner

Видит всю компанию и все страницы управления. Для операций ниже требуется Bearer персонала.

| Страница | API и параметры |
| --- | --- |
| Оформление и запись | `GET /business/profile`, `PATCH /business/profile` с непустым набором изменений → 200, полный профиль. К публичным полям добавляются `manual_confirmation`, `slot_step_minutes` (1–1440) и `client_cutoff_minutes` (от 0) |
| Каталог | Коллекции `/business/branches`, `/business/staff`, `/business/services`, `/business/offerings`. GET коллекции с фильтрами витрины или GET элемента `/{item_id}`. POST коллекции → 201, PATCH элемента → 200, DELETE → 204 и архивация. Восстановление через `{"active":true}` |
| Сотрудники и доступы | `GET /business/members` → массив без владельца. `POST /business/invitations` → 201 с `id`, `email`, `role`, `staff_id`, `branch_ids`, `active`, `invite_until`. `PUT /business/members/{member_id}/branches` с `{"branch_ids":["<B>"]}` заменяет область. `DELETE /business/members/{member_id}` → 204, отзыв доступа и сессий |
| Подписка | `GET /business/subscription` → `status`, `company_id`, `code`, `version`, `starts_at`, `ends_at`, `access_until` с продлениями, `branches`, `staff`, `branch_limit`, `staff_limit`. У пробы лимиты и версия равны `null`. `trial_active` из `/me` не учитывает платный период |
| Напоминания | `GET /business/reminders` и `PUT /business/reminders` с `{"hours":[24,2]}` → 200 в том же формате. До восьми разных целых интервалов 1–720 часов, пустой массив отключает напоминания |
| Telegram и MAX | `GET /business/bots/{channel}`, `PUT` туда же с полем `token`, `POST /business/bots/{channel}/check` без тела, `POST /business/bots/{channel}/rotate` с `id`, `version`, `token`. Ответ содержит `id`, `channel`, `bot_id`, `version`. `DELETE /business/bots/{channel}?id=<UUID>&version=1` → 204. Каналы `telegram` и `max`. В демо подключения отключены. [Правила повторов и отключения](API.md#подключения-ботов) |

Пример изменения оформления — `PATCH /business/profile` с `{"logo_url":"https://assets.example.org/mint.svg","primary_color":"#116B58","secondary_color":"#DDF5EA","manual_confirmation":false}`. Поля оформления можно очистить через `null`. Загрузки файла в API нет. После сохранения обновите публичный профиль и локальный кэш темы.

Создавайте каталог по порядку. В каждом POST можно передать свой `Idempotency-Key` (UUID). Успех возвращает объект с ID, повтор — его текущее состояние.

| POST | Пример JSON |
| --- | --- |
| `/business/branches` | `{"name":"Сад","address":"Демо, Сад, 1"}`. Без `timezone` наследуется зона компании |
| `/business/staff` | `{"name":"Мира","branch_ids":["<B>"]}`. PATCH массива заменяет его целиком |
| `/business/services` | `{"name":"Стрижка","base_price_kopecks":150000,"duration_minutes":45}` |
| `/business/offerings` | `{"branch_id":"<B>","staff_id":"<M>","service_id":"<S>","price_override_kopecks":125000}`. Тройка неизменяема, `null` сбрасывает цену к базовой |

Карточка мастера сама по себе не даёт входа. Примеры тел приглашений — `{"email":"manager@example.org","role":"branch_manager","branch_ids":["<B>"]}` или `{"email":"master@example.org","role":"staff","staff_id":"<M>"}`. Во втором случае без списка выдаются текущие активные филиалы мастера. Для ограничения передайте непустой `branch_ids`.

### Администратор филиала · branch_manager

Видит закрытый каталог и визиты только назначенных активных филиалов. Доступны чтение каталога, локальный график, ручная запись и действия с визитами. Управление каталогом, доступами, профилем, подпиской и подключениями закрыто.

**Расписание.** `GET /business/staff/{staff_id}/schedule` → 200 с `shifts` и `exceptions`. Владелец заменяет регулярные смены сразу по всем филиалам через `PUT /business/staff/{staff_id}/schedule`. Владелец или менеджер заменяет смены одного филиала через `PUT /business/staff/{staff_id}/branches/{branch_id}/schedule`. Пример тела второго PUT

```json
{"shifts":[{"branch_id":"<B>","weekday":1,"valid_from":"2030-01-07","valid_until":"2030-02-11","local_start":"09:00","local_end":"15:00"}]}
```

Ответ 200 содержит обновлённый график. Дни недели от 1 (понедельник) до 7, обе даты включены, время местное. Конец раньше начала означает переход через полночь. Пустой массив очищает смены выбранной области, исключения сохраняются.

`POST /business/staff/{staff_id}/exceptions` с `{"kind":"break","branch_id":"<B>","valid_from":"2030-01-07","valid_until":"2030-01-07","local_start":"12:00","local_end":"12:30"}` → 201 с `id`. Допустим UUID в `Idempotency-Key`. Для полной замены или удаления используйте PUT или DELETE `/business/staff/{staff_id}/exceptions/{exception_id}`. Менеджер задаёт локальные `extra`, `break` и `day_off`. Общие выходные, отпуск `vacation` и больничный `sick_leave` задаёт владелец. Для целых дней часы не нужны.

**Журнал и карточка.** С версии 0.9.0 `GET /business/appointments` возвращает объект вместо массива. Читайте `items`, для следующей страницы передавайте `offset` из `next_offset` до значения `null`. Пустой результат — `{"items":[],"next_offset":null}`. По умолчанию `limit=20&offset=0`, допустимы 1–100 строк. При смене фильтров начинайте с нуля. Порядок — `starts_at`, затем `id` по возрастанию. После изменений обновляйте список с первой страницы.

Для дня в UTC+03 используйте `GET /business/appointments?from=2030-01-07T00:00:00%2B03:00&to=2030-01-08T00:00:00%2B03:00`. Передавайте обе местные полуночи с их фактическими смещениями либо в UTC с Z. Знак плюс кодируйте как `%2B`. Можно опустить любую границу. Сервер включает ночные визиты, пересекающие [from, to), и исключает касания границ. Можно добавить `branch_id`, `staff_id` и [статус](API.md), например `status=expired` для истёкших резервов, включая ещё не обработанные задачей.

**Карточка.** `GET /business/appointments/{visit_id}` → карточка и ETag. Владелец и менеджер в пределах прав получают к полям визита, например, `{"client_name":"Демо","contact":"visitor@example.org","contact_verified":true}`. Ответ команды этих полей не содержит.

**Ручная запись.** `POST /business/appointments` с `Idempotency-Key` и Bearer владельца или менеджера. Пример личного обращения

```json
{"branch_id":"<B>","staff_id":"<M>","service_id":"<S>","starts_at":"2030-01-07T10:00:00+03:00","client_name":"Демо","in_person":true}
```

Иначе передайте один `email` или `phone`. Имя обязательно. Ответ 201 с Location и ETag, `source=manual`, `status=confirmed`, `confirmation_deadline=null`. OTP нет. Контакт неподтверждён, ручная запись не привязывается к кабинету и не получает уведомлений.

**Действия.** Владелец и менеджер используют `POST /business/appointments/{visit_id}/confirm`, `POST /business/appointments/{visit_id}/cancel` и `POST /business/appointments/{visit_id}/reschedule`. Нужны заголовки `Idempotency-Key` и `If-Match`. Только перенос принимает тело со `starts_at`. Успех → 200, карточка и свежий ETag. Доступны также исходы визита, описанные ниже.

### Мастер · staff

Постройте «Мой график» по `staff_id` из `GET /me` через `GET /business/staff/{staff_id}/schedule`. Для «Моих визитов» используйте тот же журнал и карточку, что у менеджера. Видны только свои визиты в разрешённых филиалах. Из клиентских полей приходит только `client_name`, включая `null`. Общие отпуска и больничные видны мастеру и менеджеру как `day_off`.

Из действий доступны `POST /business/appointments/{visit_id}/complete` и `POST /business/appointments/{visit_id}/no-show` без тела с обоими заголовками команды. Из `confirmed` ответ 200 со статусом `completed` либо `no_show` при выполнении условий времени. Создавать, подтверждать, отменять, переносить, менять график и читать закрытый каталог мастер не может.

## Администратор SaaS

На **`platform.salon.test`** используйте `POST /platform/sessions` с `{"email":"admin@example.org","password":"<пароль>","code":"<текущий TOTP>"}` → 200 с `access_token`, `token_type=bearer` и `expires_at`. TOTP из приложения, шесть цифр, шаг 30 секунд, повтор запрещён. Все дальнейшие запросы с отдельным PlatformBearer. `DELETE /platform/sessions/current` → 204. При отсутствии конфигурации платформы будет 503. Демо не создаёт администратора SaaS. Локальная проверка платформы — [test_platform](../tests/test_platform.py).

| Страница | API |
| --- | --- |
| Реестр | `GET /platform/companies?limit=50&offset=0` → массив с `id`, `slug`, `state`, `subscription` или `null`. Нет доступа к визитам, контактам и секретам |
| Тарифы | `GET /platform/plans` и `POST /platform/plans` для новой версии. Пример тела ниже. `days` от 1 до 3650, цена и оба лимита целые от нуля |
| Периоды | `GET /platform/companies/{company_id}/subscriptions` от пробы и `POST /platform/companies/{company_id}/subscriptions` с `{"code":"studio","version":1,"reason":"Тестовый период"}` → 201 с `company_id`, `code`, `version`, `starts_at`, `ends_at`. Основание 1–500 символов без личных данных |
| Аудит | `GET /platform/audit?company_id=<UUID>`, фильтр необязателен. Новые события первыми, поля `actor`, `key`, `occurred_at`, `action`, `company_id`, `reason` и `result` |
| Лимиты доставки | `GET /platform/delivery-limits`, `PUT /platform/delivery-limits` целиком → 200 с сохранёнными полями. [Квоты и окна](API.md#настройки-платформы) |

Пример `POST /platform/plans` и ответа 201 при первой публикации

```json
{"code":"studio","price_kopecks":99000,"days":30,"branch_limit":2,"staff_limit":8}
```

```json
{"code":"studio","price_kopecks":99000,"days":30,"branch_limit":2,"staff_limit":8,"version":1}
```

Все списки платформы принимают `limit` 1–100 (50) и `offset` от нуля (0). Для публикации, назначения и PUT лимитов обязателен UUID в `Idempotency-Key`. Повтор назначения с **новым** ключом продлевает подписку. Статусы `trial`, `active`, `expired`. Конец периода исключён. По истечении недоступны создание и перенос визитов, рост числа активных филиалов и сотрудников. Чтение, подтверждение резерва в срок, отмена и фиксация исхода сохраняются. Продление ручное. Онлайн-оплата подписок не подключена.

## Ошибки и повторы

Обрабатывайте статус HTTP и `code`. Для поддержки сохраняйте `request_id` без персональных данных и содержимого запросов. Пример 409

```json
{"code":"slot_taken","message":"Запрос отклонён","request_id":"9d75b484-c308-4ca7-88b6-96252cebdc3a"}
```

Создание визита и команды его изменения требуют `Idempotency-Key`, изменения ещё и `If-Match`. В OpenAPI некоторые заголовки помечены необязательными, поскольку отсутствие проверяется обработчиком. При обрыве связи повторите тот же метод, URL, тело, ключ и исходный If-Match в том же контексте. Защита действует после повторной проверки прав. Успешный повтор возвращает исходный снимок, текущее состояние читайте через GET. Не повторяйте автоматически отправку или погашение OTP.

| Ответ | Действие интерфейса |
| --- | --- |
| 400 `missing_key`, `invalid_version`, 428 `missing_version` | Проверьте UUID команды и заголовок If-Match с кавычками. При отсутствии версии сначала GET карточки |
| 400 `invalid_code`, `invalid_token` | Проверьте цель, компанию и срок. Предложите повторный ввод или новую выдачу |
| 401 | Сбросьте соответствующую сессию, предложите вход именно на текущем хосте |
| 403 `csrf_failed`, `forbidden` | Проверьте Origin и CSRF текущей сессии либо перечитайте права. Не повторяйте команду от другой роли |
| 403 `trial_expired`, `subscription_expired` | Обновите статус подписки у владельца, сообщите о недоступности операции клиенту |
| 404 | Недоступный хост, связь или объект. Не раскрывайте предположений о существовании чужих данных. Чужой фильтр может дать пустой список |
| 409 `slot_taken`, `unchanged_start` | Обновите слоты, предложите иной старт, после выбора создайте новую команду |
| 409 `appointment_expired`, `change_deadline`, `invalid_transition` | Перечитайте визит и обновите действия. Истечение резерва приоритетнее 412 |
| 409 `idempotency_mismatch` | Ключ уже использован для других параметров. Сверьте результат исходной операции до нового действия |
| 409 `calendar_conflict`, `branch_in_use`, `offering_exists`, `limit_reached` | Сохраните черновик, обновите график, связи, архив или лимиты. При конфликте версии бота перечитайте его GET |
| 412 `version_mismatch` | GET карточки, покажите изменения, запросите новое решение пользователя. Только затем новый ключ и свежий ETag |
| 422 | При `invalid_input` сопоставьте `details[].field` с полем формы, например `query.to`, и переведите `reason` по [контракту](API.md). Если деталей нет или массив пуст, покажите общую ошибку ввода |
| 429 `too_many_attempts`, `sms_limit` | Приостановите выдачу. По умолчанию за 15 минут до 5 выдач на контакт и 60 на источник, действуют также общие лимиты платформы. При недоступности SMS предложите выбрать email для новой проверки. Для привязки нужен исходный контакт |
| 502, 503 | Сверьте состояние интеграции и учитывайте `Retry-After`, если он есть. При `delivery_unavailable` или `sms_unavailable` канал недоступен. Не показывайте успешную доставку по факту 202 |

[Готовность по автоматическим проверкам и оставшиеся испытания](PLAN.md#передача-фронтенда).
