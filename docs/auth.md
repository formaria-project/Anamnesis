# Аутентификация: локальные аккаунты, сессии и OIDC

Этап 3 добавляет в Anamnesis людей с учётными записями: локальный вход по
паролю (Argon2id), серверные сессии с CSRF-защитой, вход через OIDC/Authentik
и административный API/CLI для управления аккаунтами, сессиями и аудитом.
API-токены (`ANAMNESIS_TOKEN` и платформенные `ana_…`) при этом не меняются и
продолжают работать как раньше.

Важно про границы этапа:

- В этом этапе реализован **только JSON-API входа** — маршруты `/ui/auth/*`.
  HTML/JS-страницы консоли `/ui` относятся к этапу 5; сейчас `GET /ui/` и
  другие страницы не обслуживаются (при включённом UI приложение отвечает на
  них `404`). Не рассчитывайте на готовый веб-интерфейс.
- **Браузерная сессия не даёт доступа к публичному API.** `/remember`,
  `/recall`, `/platform/whoami` и остальные data/платформенные маршруты
  принимают только API-токен; cookie сессии игнорируются.
- **API-токены (включая legacy `ANAMNESIS_TOKEN`) не дают доступа к `/ui`.**
  Сессия читается только из HttpOnly-cookie; заголовок с токеном не создаёт
  сессию и не аутентифицирует `/ui/auth/session`.
- **Административный API аутентификации** (`/platform/accounts*`,
  `/platform/auth/events`, `/platform/group-map*`) требует **root-токен**:
  `is_root=true` есть только у legacy-токена `ANAMNESIS_TOKEN` (и у
  тестового режима `ANAMNESIS_ALLOW_INSECURE=1`). Браузерная сессия получает
  `401`, обычный платформенный `ana_`-токен (даже с ролью `admin`) — `403`.
  root-аккаунт в `platform_account` — это отдельное свойство аккаунта; сам по
  себе он не превращает сессию или платформенный токен в root-токен.
- Самостоятельной регистрации, восстановления пароля по e-mail, MFA и
  OIDC-разлогина на стороне провайдера нет.

Подробности по API — [api.md](api.md), по платформе и профилям —
[platform.md](platform.md) и [teamwork.md](teamwork.md), по хранению —
[storage.md](storage.md) и [postgres.md](postgres.md), по эксплуатации —
[ops.md](ops.md), по угрозам — [SECURITY.md](../SECURITY.md).

## Три контура доступа

| Контур | Маршруты | Чем аутентифицируется | Где проверяется |
|---|---|---|---|
| Публичный API | `/remember`, `/recall`, `/memories`, `/stats`, `/platform/whoami`, `/platform/teams` и т. д. | API-токен: `X-Context-Token` или `Authorization: Bearer` (legacy `ANAMNESIS_TOKEN` или `ana_…`) | `_resolve_request_identity` -> `Identity` |
| Веб-консоль `/ui` | `/ui/auth/*` (в этом этапе — только JSON входа) | HttpOnly-cookie сессии `__Host-anamnesis_session` / `anamnesis_session` | `_resolve_ui_identity` -> `Identity` + строка сессии |
| Админ-API аутентификации | `/platform/accounts*`, `/platform/auth/events`, `/platform/group-map*` | только root-токен (`is_root=true`) | `Depends(require_token)` + `_require_root_identity` |

Публичные без аутентификации: `/health`, `/docs`, `/redoc`, `/openapi.json`,
`/favicon.ico`. Маршруты `/ui/auth/methods`, `/ui/auth/local`,
`/ui/auth/oidc/start`, `/ui/auth/oidc/callback` не требуют сессии — это точки
входа; остальные `/ui/auth/*` требуют действующую сессию.

В middleware `/ui`-пути и остальные пути разводятся до вызова обработчика:
для `/ui*` берётся только cookie сессии, для всего остального — только
заголовок токена. Поэтому cookie не «протекает» в API, а API-токен — в `/ui`.
Единственное исключение — тестовый/локальный `ANAMNESIS_ALLOW_INSECURE=1` без
`ANAMNESIS_TOKEN`: тогда API открыт без токена (и `/ui` при этом всё равно
работает только по сессиям). В production этот флаг не используется.

При включённом `ANAMNESIS_UI=1` и пустом `ANAMNESIS_TOKEN` сервис стартует,
если есть хотя бы один способ входа в консоль (локальные аккаунты, OIDC или
break-glass), но публичный API без заголовка отвечает `401`: браузерная сессия
его не открывает, а другого токена нет. Для доступа к API в такой конфигурации
нужен выпущенный `ana_`-токен или legacy-токен.

## Включение: `ANAMNESIS_UI`

| Значение `ANAMNESIS_UI` | Поведение |
|---|---|
| `0` (по умолчанию) или любое, кроме `1` | middleware отвечает `404` на любой путь `/ui` и `/ui/...` (включая `/ui/auth/*`, `/ui/api/*`, статику); API работает как раньше. Обработчики `/ui/auth/*` дополнительно сами отдают `404`. |
| `1` | Маршруты `/ui/auth/*` доступны. Уже выданные сессии и таблицы не удаляются при выключении, но маршруты закрыты, пока UI выключен. |

Переменные этапа 3 читаются из окружения:

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `ANAMNESIS_UI` | `0` | `1` — включить JSON-API входа `/ui/auth/*` |
| `ANAMNESIS_AUTH_COOKIE_SECURE` | `1` | `1` (любое значение, кроме `0`) — cookie с `Secure` и именами `__Host-*`; `0` — без `Secure` и без префикса, только для локального HTTP |
| `ANAMNESIS_AUTH_SESSION_TTL` | `43200` | Абсолютный срок жизни сессии, секунды (12 ч); меньше `1` не бывает |
| `ANAMNESIS_AUTH_SESSION_IDLE` | `7200` | Таймаут бездействия, секунды (2 ч); меньше `1` не бывает |
| `ANAMNESIS_AUTH_MAX_FAILS` | `10` | Сколько неудачных входов с одного `username`+IP допускается в окне |
| `ANAMNESIS_AUTH_FAIL_WINDOW` | `900` | Окно подсчёта неудач, секунды (15 мин) |
| `ANAMNESIS_AUTH_ARGON2_TIME` | `3` | Argon2id `time_cost` (не меньше `1`) |
| `ANAMNESIS_AUTH_ARGON2_MEMORY` | `65536` | Argon2id `memory_cost` в KiB (64 МиБ; не меньше `8192`) |
| `ANAMNESIS_AUTH_ARGON2_PARALLELISM` | `2` | Argon2id `parallelism` (не меньше `1`) |
| `ANAMNESIS_AUTH_PASSWORD_MIN` | `12` | Минимальная длина пароля; значение меньше `8` поднимается до `8` (читается при импорте модуля) |
| `ANAMNESIS_AUTH_PASSWORD_MAX` | `256` | Максимальная длина пароля; значение меньше `64` поднимается до `64` (читается при импорте модуля) |
| `ANAMNESIS_TRUSTED_PROXY` | `0` | `1` — брать IP клиента из первого значения `X-Forwarded-For`; включайте только за доверенным reverse proxy |
| `ANAMNESIS_OIDC_*` | — | Настройки OIDC, см. раздел ниже |

При старте (lifespan) выполняются `_check_exposure()`, `init_db()` и
`_validate_ui_startup()`. При `ANAMNESIS_UI=1` проверяется:

1. Если в `platform_account` есть хотя бы один аккаунт с непустым
   `password_hash`, а `argon2-cffi` не установлен — `RuntimeError` с просьбой
   установить `requirements-auth.txt`.
2. Частично заданные `ANAMNESIS_OIDC_*` (или иная ошибка конфигурации OIDC) —
   `RuntimeError`, а не тихое отключение OIDC.
3. Должен существовать хотя бы один способ входа: локальные аккаунты с
   паролем и Argon2id, корректно настроенный OIDC **или** заданный
   `ANAMNESIS_TOKEN` (break-glass). `ANAMNESIS_ALLOW_INSECURE=1` способом входа
   не считается.
4. Старые OIDC-потоки (`platform_auth_flow`) старше суток удаляются
   (`purge_flows`).

Если `ANAMNESIS_UI=0`, эти проверки не выполняются. При пустом
`ANAMNESIS_TOKEN` и `ANAMNESIS_UI=0` без `ANAMNESIS_ALLOW_INSECURE=1` старт
невозможен (обычная проверка `_check_exposure`). При `ANAMNESIS_UI=1` пустой
`ANAMNESIS_TOKEN` допустим, если есть локальный аккаунт или OIDC; публичный
API тогда остаётся token-only.

## Локальные аккаунты

Аккаунт — строка `platform_account` в **default**-хранилище (control plane,
`public` для PostgreSQL). Таблица создаётся аддитивно; подробная схема —
в [storage.md](storage.md) и [postgres.md](postgres.md).

| Поле | Смысл |
|---|---|
| `id` | Числовой идентификатор |
| `username` | Уникальное имя входа; нормализуется: NFKC, trim, нижний регистр; шаблон `[a-z][a-z0-9_.-]{1,47}` (2–48 символов, начинается с латинской буквы) |
| `email` | Необязательный адрес; нормализуется (trim, нижний регистр), до 254 символов; пустой хранится как `NULL`; уникальность — частичный уникальный индекс по непустым значениям (`409` при дубликате) |
| `display_name` | Отображаемое имя, по умолчанию совпадает с `username`; пробелы схлопываются, управляющие символы запрещены, до 128 символов |
| `password_hash` | PHC-строка Argon2id или `''`, если локальный пароль не задан (аккаунт только для OIDC) |
| `status` | `active` или `disabled`; отключение отзывает все сессии аккаунта, вход запрещён |
| `is_root` | Признак глобального root-аккаунта (0/1) |
| `root_source` | `local` — root выдан CLI/админ-API; `oidc` — выдан группой Authentik; `''` — не root |
| `profile_slug` | Уникальный slug личного профиля (`platform_profile`), он же store `u_<slug>` |
| `created_at`, `updated_at`, `last_login_at` | Метки времени UTC (ISO-8601 с секундами); `last_login_at` — последний успешный вход |

Публичное представление аккаунта (`account_dict`) содержит `id`, `username`,
`email`, `display_name`, `status`, `is_root`, `root_source`, `profile`,
`profile_name`, `profile_status`, `profile_tenant`, `has_password`,
`created_at`, `updated_at`, `last_login_at`. `password_hash` и хеши
токенов/сессий наружу не отдаются.

Создание аккаунта (`POST /platform/accounts`, CLI или автосоздание по OIDC):

- проверяет уникальность `username` и `profile_slug`;
- выбирает свободный slug личного профиля из `username` (если не задан
  явно; `default` зарезервирован);
- создаёт `platform_tenant` `u_<slug>`, `platform_profile` и пустой
  физический tenant store (`_ensure_tenant_store`); при сбое инициализации
  store админ-API удаляет только что созданный аккаунт и отвечает `500`;
- по умолчанию `is_root=false`, `root_source=''`; `is_root=true` даёт
  `root_source='local'`;
- пароль необязателен: без него аккаунт может входить только через
  привязанную OIDC-identity.

Удаления аккаунта через API или CLI нет (внутренняя `delete_account`
используется только для отката неудачного создания). Аккаунт можно отключить
(`status=disabled`) и включить обратно; данные его store при этом сохраняются.

### Пароли и Argon2id

- Хеширование — только Argon2id через `argon2-cffi` (`type=Type.ID`), в БД
  хранится PHC-строка вида `$argon2id$...`; пароль в открытом виде не
  хранится и не логируется.
- Параметры по умолчанию: `time_cost=3`, `memory_cost=65536` (64 МиБ),
  `parallelism=2`, `hash_len=32`, `salt_len=16`; переопределяются
  `ANAMNESIS_AUTH_ARGON2_TIME/MEMORY/PARALLELISM`.
- При успешном локальном входе, если `PasswordHasher.check_needs_rehash`
  считает сохранённый хеш устаревшим относительно текущих параметров,
  пароль перехешируется прозрачно для пользователя (`platform_account.
  password_hash` и `updated_at` обновляются).
- Политика пароля: длина от `ANAMNESIS_AUTH_PASSWORD_MIN` (по умолчанию 12)
  до `ANAMNESIS_AUTH_PASSWORD_MAX` (по умолчанию 256), пароль не может
  состоять только из пробелов. Требований к классам символов нет. Ошибка
  политики — `AuthError`; через API — `400`, в CLI — код возврата 2.
- `scripts/auth_admin.py` умеет генерировать пароль (`--generate`; по
  умолчанию 24 символа, диапазон ограничен политикой и 128 символами):
  случайные буквы, цифры и `-_!%+.:=`, обязательно есть строчная, заглавная
  и цифра. Сгенерированный пароль печатается один раз.
- Для несуществующего логина выполняется фиктивная Argon2-проверка
  (`dummy_verify`), чтобы время ответа не выдавало отсутствие аккаунта.
- При отключённом `argon2-cffi` локальный вход отвечает `503`; если в БД уже
  есть локальные аккаунты, старт с `ANAMNESIS_UI=1` не проходит.

## Роль сессии, профиль и команды

Успешный вход создаёт `Identity` от имени личного профиля аккаунта: тенант —
`u_<profile_slug>`, роль `admin`, скоупы `read/write/admin` (владелец своего
личного store). Это **не** платформенный токен и не root-токен.

- В личном store сессия видит данные своего профиля и, как владелец, может
  писать/читать их через будущие `/ui`-маршруты этапа 5. Публичный API с
  cookie не работает, поэтому «личный store по сессии» сейчас доступен только
  метаданным `/ui/auth/session`.
- Заголовок `X-Context-Team: <team>` (алиас `X-Anamnesis-Team`) на запросе к
  `/ui/auth/*` выбирает общий store команды, если профиль — участник
  (`platform_member`) или аккаунт помечен `is_root`. Неизвестная команда —
  `404`, отсутствие membership у не-root — `403`, недопустимый slug — `400`
  (`_team_identity`). Ответ `/ui/auth/session` показывает эффективную `role`,
  `team`, `space` (`personal`/`team`).
- Членство в команде хранится в `platform_member` с колонкой `source`:
  `manual` (назначено админом/API) или `oidc` (синхронизировано с группой
  Authentik при OIDC-входе). Ручные назначения OIDC-синхронизация не
  перезаписывает; подробнее — [teamwork.md](teamwork.md).
- `is_root` у аккаунта позволяет сессии выбирать любую активную команду без
  membership (та же административная модель, что у root-токена). На
  админ-API это не распространяется: туда сессия не проходит вообще.

## Сессии

Сессия — строка `platform_session` в default-хранилище.

- Токен сессии — случайные 256 бит (`secrets.token_urlsafe(32)`), в БД
  хранится только `SHA-256(token)`; сырой токен есть только в cookie.
- CSRF-токен — отдельные случайные 256 бит, в БД хранится только
  `SHA-256(csrf)`.
- Абсолютный срок (`expires_at`) — `ANAMNESIS_AUTH_SESSION_TTL` (43200 с).
  Idle-срок — `ANAMNESIS_AUTH_SESSION_IDLE` (7200 с) от `last_seen_at`.
  `last_seen_at` обновляется при обращении к `/ui` не чаще раза в
  `min(60, idle/2)` секунд (при default idle 7200 — раз в 60 с).
- Сессия недействительна, если `revoked_at` заполнен, истёк `expires_at`, истёк
  idle-срок, аккаунт или его профиль не `active`. При обнаружении такого
  запроса `resolve_session` проставляет `revoked_at` (сессия остаётся в БД).
- Отзыв: `POST /ui/auth/logout` (текущая), `POST /ui/auth/logout-all` (все
  сессии аккаунта), `DELETE /ui/auth/sessions/{id}` (своя сессия), админ-API
  (`/platform/accounts/{id}/sessions*`), CLI (`sessions revoke`). Отключение
  аккаунта и сброс пароля админом отзывают все его сессии.
- Смена собственного пароля (`POST /ui/auth/password`) отзывает все прочие
  сессии, затем **ротирует** текущую: старая сессия и её CSRF-токен
  отзываются, выдаются новая сессия, новый токен и новая CSRF-cookie.
- `GET /ui/auth/sessions` и админ-API перечисляют только активные сессии
  (`revoked_at IS NULL` и не истёкшие); поля: `id`, `created_at`,
  `expires_at`, `last_seen_at`, `revoked_at`, `user_agent`, `current`,
  `active`. Хеши токенов, CSRF и IP в выдачу не попадают.

Cookie (имя зависит от `ANAMNESIS_AUTH_COOKIE_SECURE`; при значении по
умолчанию `1` используются префиксы `__Host-`):

| Назначение | `secure=1` | `secure=0` | Атрибуты |
|---|---|---|---|
| Сессия | `__Host-anamnesis_session` | `anamnesis_session` | `HttpOnly`, `SameSite=Lax`, `Path=/`, `Secure` (при secure=1), `Max-Age=<SESSION_TTL>`; без `Domain` |
| CSRF | `__Host-anamnesis_csrf` | `anamnesis_csrf` | `SameSite=Lax`, `Path=/`, `Secure` (при secure=1), `Max-Age=<SESSION_TTL>`; **не** `HttpOnly` — значение должно читаться JS консоли |
| OIDC state | `__Host-anamnesis_oidc` | `anamnesis_oidc` | `HttpOnly`, `SameSite=Lax`, `Path=/`, `Secure` (при secure=1), `Max-Age=<OIDC_FLOW_TTL>` |

`__Host-` требует HTTPS в браузере. Для локальной отладки по plain HTTP
задайте `ANAMNESIS_AUTH_COOKIE_SECURE=0`; имена cookie тогда будут без
префикса, а `Secure` снят. JSON-ответы, формируемые `_auth_json` (успешный
вход, `/ui/auth/session`, списки и т. п.), ответы с ошибкой локального входа и
OIDC-редиректы имеют `Cache-Control: no-store`; у `_auth_json`-ответов также
`Pragma: no-cache`. Ответы, которые FastAPI формирует из `HTTPException`
(`403` Origin/CSRF, `404` выключенного UI/OIDC, `422` валидации, `503`), этой
гарантии не несут — не кэшируйте их на прокси.

## CSRF и проверка Origin/Referer

Изменяющие запросы `/ui/auth/*` (кроме самого входа и OIDC callback)
защищены двумя проверками:

1. **Origin/Referer.** Хост из `Origin` (если он есть), иначе из `Referer`,
   должен совпадать с `Host` запроса без учёта регистра; схема не сравнивается
   (TLS обычно терминируется на reverse proxy). Если оба заголовка
   отсутствуют или `Host` пуст — `403 cross-origin request rejected`. Для
   `POST /ui/auth/local` проверка обязательна; `GET /ui/auth/oidc/start`
   отклоняет запрос только при наличии `Origin`/`Referer` с чужим хостом
   (отсутствие заголовков допустимо). `GET /ui/auth/oidc/callback` защищён
   одноразовым `state` и state-cookie, а не Origin.
2. **CSRF.** Заголовок `X-CSRF-Token` или `X-Anamnesis-CSRF` (берётся первый
   непустой) должен побайтно совпадать с cookie `__Host-anamnesis_csrf` /
   `anamnesis_csrf`, а `SHA-256(заголовок)` должен совпадать с
   `platform_session.csrf_hash`. При несовпадении — `403 csrf check failed`.
   Токен возвращается в JSON успешного входа и `GET /ui/auth/session`
   (`csrf_token`). Если cookie CSRF потеряна или не совпадает с хешем сессии,
   `GET /ui/auth/session` выдаёт новый CSRF-токен, обновляет `csrf_hash`
   сессии и ставит новую cookie; старый токен становится недействительным.

Проверка CSRF выполняется для `POST /ui/auth/logout`, `POST
/ui/auth/logout-all`, `DELETE /ui/auth/sessions/{id}`, `POST
/ui/auth/password`. Порядок: Origin -> наличие сессии (`401`) -> CSRF
(`403`). Успешный `POST /ui/auth/local` сам создаёт сессию и CSRF-токен, ему
CSRF-заголовок не нужен (только Origin/Referer).

Если `Origin`/`Referer` отсутствует в запросе к `POST /ui/auth/local`,
вернётся `403`: curl и не-браузерные клиенты должны передавать, например,
`-H "Origin: http://localhost:8090"` или `-H "Referer: …"`, совпадающий с
`Host`.

## Ограничение попыток входа

- Ключ лимита (`rate_key`) — `SHA-256(lower(username.strip())+"|"+ip_hash)`,
  где `ip_hash` — `SHA-256("anamnesis-ip:"+IP)`. Сырой IP и имя пользователя
  в `rate_key` не хранятся.
- По умолчанию после `ANAMNESIS_AUTH_MAX_FAILS=10` событий `login_fail` за
  `ANAMNESIS_AUTH_FAIL_WINDOW=900` секунд следующий вход с этой парой
  `username`+IP получает `429 too many login attempts`, `Retry-After` (секунды
  до конца окна, не меньше 1) и событие `login_locked`; даже верный пароль в
  этот период отклоняется. Окно скользящее от первого отказа в нём; другая
  пара `username`+IP (в том числе после смены имени или IP) считается отдельно.
- Лимит считается по строкам `platform_auth_event` в default-БД, поэтому он
  общий для всех HTTP-воркеров, но привязан к паре username+IP, а не к
  аккаунту глобально.
- Ответ на неверный пароль, неизвестный логин и отключённый аккаунт
  одинаков: `401 {"detail": "invalid username or password"}`. Разница видна
  только в аудите (`detail` = `invalid` или `disabled`).
- IP для аудита и лимита: при `ANAMNESIS_TRUSTED_PROXY=1` берётся первый
  адрес из `X-Forwarded-For`, иначе адрес TCP-клиента. В БД и аудит пишется
  только `SHA-256`-хеш IP.

## OIDC / Authentik

Поддерживается Authorization Code + PKCE (`S256`) с confidential-клиентом
(`client_secret` в форме обмена кода). Провайдер по умолчанию — Authentik;
`ANAMNESIS_OIDC_PROVIDER` задаёт имя провайдера, которое используется как
`platform_identity.provider` и `platform_group_map.provider`.

### Настройки

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `ANAMNESIS_OIDC_ISSUER` | — | Базовый URL issuer, например `https://authentik.example/application/o/anamnesis/`; завершающий `/` отбрасывается; query/fragment/userinfo запрещены |
| `ANAMNESIS_OIDC_CLIENT_ID` | — | Идентификатор клиента |
| `ANAMNESIS_OIDC_CLIENT_SECRET` | — | Секрет клиента; в аудит, логи и тексты ошибок не попадает |
| `ANAMNESIS_OIDC_REDIRECT_URI` | — | Абсолютный URL callback, например `https://anamnesis.example/ui/auth/oidc/callback`; должен совпадать с настройкой IdP |
| `ANAMNESIS_OIDC_PROVIDER` | `authentik` | Имя провайдера (строчные латинские буквы/цифры/`_.-`, до 32 символов) |
| `ANAMNESIS_OIDC_SCOPES` | `openid profile email` | Скоупы через пробел; обязательно должен быть `openid` |
| `ANAMNESIS_OIDC_TIMEOUT` | `10` | Таймаут каждого HTTP-запроса к IdP, секунды (положительное число) |
| `ANAMNESIS_OIDC_AUTO_CREATE` | `0` | `1` — автосоздавать аккаунт при первом входе; требует `ALLOWED_DOMAINS` и/или `ALLOWED_GROUPS` |
| `ANAMNESIS_OIDC_ALLOWED_DOMAINS` | пусто | Список доменов через запятую (нижний регистр); учитывается только для автосоздания и только при `email_verified=true` |
| `ANAMNESIS_OIDC_ALLOWED_GROUPS` | пусто | Список имён групп через запятую (с учётом регистра); учитывается только для автосоздания |
| `ANAMNESIS_OIDC_LINK_EMAIL` | `0` | `1` — при первом входе привязать identity к существующему аккаунту с тем же подтверждённым e-mail |
| `ANAMNESIS_OIDC_FLOW_TTL` | `600` | Время жизни OIDC-потока и state-cookie, секунды |

Правила конфигурации:

- OIDC включён, только если задана хотя бы одна из четырёх основных
  переменных: `ISSUER`, `CLIENT_ID`, `CLIENT_SECRET`, `REDIRECT_URI`. Если не
  задана ни одна — OIDC выключен, даже если заданы прочие `ANAMNESIS_OIDC_*`.
- Если задана хотя бы одна, должны быть заданы все четыре; при отсутствии
  какой-либо — ошибка конфигурации (`AuthError`). На старте с `ANAMNESIS_UI=1`
  это `RuntimeError`, `GET /ui/auth/oidc/start` отвечает `503
  {"detail": "OIDC is not configured correctly"}`, callback уводит на
  `/ui/?auth_error=oidc_not_configured`, а `/health` показывает
  `auth.oidc=false` и `auth.oidc_error="invalid_configuration"`.
- `AUTO_CREATE=1` без непустых `ALLOWED_DOMAINS` и `ALLOWED_GROUPS` — ошибка
  конфигурации: иначе любой пользователь IdP получал бы аккаунт.
- `ISSUER` и `REDIRECT_URI` должны быть `https`; `http` допустим только для
  loopback (`localhost`, `127.0.0.1`, `::1`) — для локальной разработки.
  Userinfo и fragment в URL запрещены. Endpoint'ы discovery (`authorization`,
  `token`, `userinfo`) проверяются так же.
- Редиректы HTTP-клиента OIDC не выполняются (`follow_redirects=False`);
  любой не-2xx ответ, включая 3xx, — ошибка.

### Поток входа

1. `GET /ui/auth/oidc/start?next=<путь>` — без сессии; заголовок
   `X-Context-Team` на старте не используется. При выключенном UI — `404`.
   Если передан `Origin`/`Referer` с чужим хостом — `403`. Проверяются
   настройки (ошибка — `503`, OIDC не настроен — `404`).
2. Сервер загружает `{issuer}/.well-known/openid-configuration`, проверяет,
   что `issuer` документа после нормализации совпадает с настроенным, а
   `authorization_endpoint`, `token_endpoint`, `userinfo_endpoint` — безопасные
   URL. Ошибка discovery — `502 {"detail":"OIDC discovery failed","code":…}`
   (код — из `OidcError`, см. ниже), событие `oidc_fail` с тем же кодом.
3. Генерируются PKCE `code_verifier` (43–128 символов, `token_urlsafe(64)`) и
   `code_challenge = BASE64URL(SHA-256(verifier))` без padding, случайный
   `state`. В `platform_auth_flow` сохраняются `SHA-256(state)`,
   `provider`, `code_verifier`, `redirect_uri`, `next_path`, `created_at`,
   `expires_at`; в аудит — `oidc_start`.
4. Ответ — `302` на `authorization_endpoint` с параметрами `response_type=code`,
   `client_id`, `redirect_uri`, `scope`, `state`, `code_challenge`,
   `code_challenge_method=S256` (существующие query-параметры endpoint
   сохраняются). Ставится HttpOnly state-cookie со значением `state` и
   `Max-Age=OIDC_FLOW_TTL`. В URL нет `client_secret` и токенов.
5. IdP возвращает браузер на `GET /ui/auth/oidc/callback?code=…&state=…`
   (или `?error=…`). Callback без сессии; при выключенном UI — `404`.
   Проверки по порядку:
   - настройки OIDC; если выключены/некорректны — `303` на
     `/ui/?auth_error=oidc_not_configured`;
   - `state` из query равен `state` из cookie (сравнение
     `secrets.compare_digest`) и длина не больше 512; иначе `oidc_fail`
     `state_mismatch` и `303 /ui/?auth_error=state_mismatch`;
   - `consume_flow`: поток с таким `SHA-256(state)` существует, `used_at`
     пуст, `provider` совпадает, `expires_at` в будущем; поток помечается
     `used_at` (одноразово); иначе `state_invalid`;
   - если в query есть `error` (IdP отказал) — `idp_denied` (поток уже
     погашен);
   - если нет `code` или он длиннее 4096 — `missing_code`;
   - discovery, обмен кода (`exchange_code`) и `fetch_userinfo`; ошибки
     `OidcError` дают `auth_error=<код>`;
   - поиск/создание аккаунта и синхронизация групп; отказы
     `OidcLoginError` дают `auth_error=<код>`; отсутствие сессии после
     создания — `session_failed`; ошибка инициализации store нового
     аккаунта — `store_init_failed`;
   - успех: `303` на сохранённый `next_path` (по умолчанию `/ui/`), ставятся
     session+CSRF cookie, state-cookie удаляется; в аудит — `oidc_login_ok`.
6. Любая ошибка callback'а: `303` на `/ui/?auth_error=<код>` (браузер сам
   откроет `/ui/`, которого в этом этапе ещё нет), `Cache-Control: no-store`,
   state-cookie удаляется. Код нормализуется `_safe_error_code`: если он не
   соответствует `[a-z][a-z0-9_]{0,47}`, подставляется `auth_failed`; в
   редирект и аудит попадает только код, не тексты ошибок, не `code`, не
   токены. Если discovery/обмен/userinfo упали на callback, поток уже
   погашен — повторить callback с тем же `state` нельзя, нужен новый старт.

`next` после старта принимается только как относительный путь внутри `/ui`
(`/ui` или `/ui/...`), до 512 символов, без схемы/хоста, обратного слэша,
управляющих символов, `%2e`/`%2f`/`%5c` и сегментов `.`/`..`; иначе
подменяется на `/ui/`. Внешние редиректы (open redirect) невозможны.

Одноразовость потока гарантируется в БД (`used_at`), поэтому `state` нельзя
переиспользовать даже при параллельных запросах; state-cookie — дополнительная
привязка к браузеру. Сессия не создаётся до успешного завершения всех шагов.

### Что именно проверяет OIDC-клиент

- **ID-token не используется и не проверяется.** В `exchange_code`
  запрашивается только `access_token`; подпись, `iss`, `aud`, `nonce` и срок
  ID-token не валидируются, потому что ID-token не участвует во входе. Не
  полагайтесь на этот поток как на проверку подписанного ID-token.
- Пользовательские данные берутся из **userinfo** (`GET userinfo_endpoint` с
  `Authorization: Bearer <access_token>`). Если в ответе есть `iss`, он
  должен совпадать с настроенным issuer; `sub` обязателен (непустая строка,
  до 255 символов); `email` — строка или пусто; `email_verified` — bool или
  строка (приводится к `true` только `"true"` в любом регистре); `groups` —
  если поле есть, то только список строк (иначе ошибка). Прочие поля
  (`name`, `preferred_username` и т. п.) отбрасываются. Из `sub` и `email`
  строятся `provider`/`subject` identity и `email`/`email_verified`.
- Сетевая часть — `httpx.AsyncClient(timeout=<TIMEOUT>, follow_redirects=False)`;
  Authlib/JWT не используются. Тексты `OidcError` не содержат секретов
  (`client_secret`, `code`, `code_verifier`, `access_token`), а из тела
  HTTP-ошибки берутся только диагностические поля `error`,
  `error_description`, `detail`, `message` (иначе короткий текст, обрезанный
  до 200 символов после вычищения секретов); произвольные поля не эхоятся.

### Коды ошибок OIDC

`OidcError.code` (модуль `server/auth_oidc.py`):

| Группа | Коды |
|---|---|
| Конфигурация/URL | `issuer_invalid`, `endpoint_insecure`, `config_invalid` |
| Discovery | `discovery_network`, `discovery_http`, `discovery_json`, `discovery_invalid`, `issuer_mismatch` |
| Обмен кода | `token_invalid_request`, `token_network`, `token_http`, `token_json`, `token_invalid` |
| Userinfo | `userinfo_invalid_request`, `userinfo_network`, `userinfo_http`, `userinfo_json`, `userinfo_invalid`, `issuer_mismatch` |

Дополнительные коды маршрутов (в `auth_error`/аудите): `oidc_not_configured`,
`state_mismatch`, `state_invalid`, `idp_denied`, `missing_code`,
`identity_orphan`, `account_disabled`, `profile_disabled`, `not_allowed`,
`not_provisioned`, `store_init_failed`, `session_failed`, `login_failed`,
`auth_failed` (fallback), а также коды `OidcError` выше, если ошибка получена
на callback. На `GET /ui/auth/oidc/start` ошибка discovery отдаётся как `502`
с JSON `{"detail":"OIDC discovery failed","code":"<код>"}`; ошибки
конфигурации — `503`; отсутствие OIDC — `404`.

### Поиск аккаунта, `auto_create`, `link_email`

- Сначала ищется `platform_identity` по `(provider, sub)`.
  - Если найдена, аккаунт должен быть активен, а его профиль — `active`;
    иначе `account_disabled`/`profile_disabled`. У identity обновляются
    `email` (только при подтверждённом) и `email_verified`, `last_login_at`.
  - `ALLOWED_DOMAINS`/`ALLOWED_GROUPS` на уже привязанную identity не влияют:
    они ограничивают только автосоздание.
- Если identity нет и `ANAMNESIS_OIDC_LINK_EMAIL=1`, при
  `email_verified=true` и непустом e-mail ищется аккаунт с таким
  `platform_account.email`. Найденный аккаунт должен быть активен и иметь
  активный профиль; к нему привязывается identity, вход продолжается
  (`linked=true`). Неподтверждённый e-mail для привязки не используется.
- Если аккаунт всё ещё не найден:
  - при `AUTO_CREATE=0` (по умолчанию) — отказ `not_provisioned`;
  - при `AUTO_CREATE=1` — `allowed_to_provision`: должен быть задан хотя бы
    один из списков; если заданы **оба**, нужны **оба** условия (строгий
    AND): подтверждённый e-mail с доменом из `ALLOWED_DOMAINS` **и** хотя бы
    одна группа из `groups` в `ALLOWED_GROUPS`. Домен берётся только из
    `email_verified=true`; иначе `not_allowed`.
  - Создаётся аккаунт без пароля: username — из локальной части e-mail (или
    `user`), с уникализацией; `display_name` = username; `email` сохраняется
    только если он подтверждён; личный профиль/store `u_<slug>` создаётся;
    `platform_identity` привязывается с `email_verified`. В аудит пишется
    `account_create` с `detail=auto_provision`, в `oidc_login_ok` —
    `detail=created`.
- После входа обновляется `platform_account.last_login_at`; в аудит пишется
  `oidc_login_ok` (`detail` = `created`, `linked` или `login`).

Ограничение: группы/домены из `platform_group_map` применяются только в
момент OIDC-входа; фоновой синхронизации и SCIM нет. Если пользователь
потерял группу, изменения вступят в силу при его следующем входе (или при
следующем входе после изменения правил).

### Группы -> команды и root

Правила хранятся в `platform_group_map`: `provider`, `group_name`,
`team_slug` (может быть пустым, если правило только выдаёт root), `role`
(`reader`|`editor`|`admin`, по умолчанию `reader`), `grant_root` (0/1),
`enabled` (0/1). Управление — только root-токеном через
`/platform/group-map*` или строкой в БД; правила с `enabled=0` игнорируются.

При каждом успешном OIDC-входе `sync_groups`:

- берёт включённые правила своего `provider`, чьё `group_name` точно (с
  учётом регистра) есть в `groups` пользователя;
- для каждой команды выбирает **наибольшую** роль среди совпавших правил:
  `reader` < `editor` < `admin`; членство создаётся/обновляется только у
  активной команды (`platform_team.status='active'`) — правило для
  несуществующей или отключённой команды ничего не меняет;
- если членства нет — создаёт `platform_member` с `source='oidc'`; если есть
  `source='oidc'` — обновляет роль; если есть `source='manual'` — **не
  трогает** (`manual_untouched`);
- удаляет только устаревшие `source='oidc'`-членства профиля (для команд,
  которых больше нет среди желаемых); ручные членства не удаляются;
- root: если хотя бы одно совпавшее правило имеет `grant_root=1`, аккаунту
  ставится `is_root=1, root_source='oidc'` (если он ещё не root). Если
  аккаунт — root с `root_source='oidc'` и больше ни одна группа не даёт
  `grant_root`, root снимается (`is_root=0`, `root_source=''`). Локальный
  root (`root_source='local'`) не снимается и не перезаписывается; если
  локальный root входит через группу с `grant_root`, его `root_source`
  остаётся `local`;
- изменения root сопровождаются аудитом `root_grant`/`root_revoke` с
  `detail=group_mapping`; если менялись членства или были пропущены ручные,
  пишется `group_sync` с JSON `{granted, updated, removed,
  manual_untouched}`.

Важно: `sync_groups` меняет **только** строки `source='oidc'` и
`root_source='oidc'`. Ручные назначения через админ-API/CLI
(`platform_member.source='manual'`, `root_source='local'`) не
перезаписываются. Высшая роль при нескольких группах выбирается в пределах
одного входа; при смене состава групп роль пересчитывается на следующем
входе.

## Административный API аутентификации

Все маршруты ниже объявлены с `dependencies=[Depends(require_token)]` и
дополнительно вызывают `_require_root_identity()`. Поэтому:

- без токена/с сессией — `401 invalid or missing token`;
- с `ana_`-токеном без `admin`-скоупа — `403 token scope 'admin' required`;
- с `ana_`-токеном с `admin`-скоупом (но `is_root=false`) — `403 root token
  required`;
- с legacy `ANAMNESIS_TOKEN` (`is_root=true`) — доступ разрешён;
- в тестовом режиме `ALLOW_INSECURE=1` без `TOKEN` любой запрос получает
  legacy-root identity — только для тестов/отладки.

Это отдельный контур от `/platform/teams`, `/platform/tokens` и т. д.;
браузерная сессия не принимается ни здесь, ни в остальном `/platform/*`.
Тело ответа на ошибки FastAPI/Pydantic — `{"detail": …}`; ошибки валидации
полей — `422`.

### Аккаунты

| Метод и путь | Тело / параметры | Ответ и ошибки |
|---|---|---|
| `GET /platform/accounts` | `status?` (`active`\|`disabled`), `query?` (поиск по username/email/display_name, до 128), `limit?` (1…500, по умолчанию 200), `offset?` (>=0) | `{ok, items:[account…], limit, offset}`; неверный `status` — `400` |
| `POST /platform/accounts` | `{username, password?, email?, display_name?, is_root?}` | `{ok, account}`; дубликат username/email — `409`; невалидные поля/пароль — `400`; ошибка создания store — `500` (аккаунт откатывается) |
| `GET /platform/accounts/{account_id}` | — | `{ok, account:{…, identities:[…]}}`; нет аккаунта — `404` |
| `PATCH /platform/accounts/{account_id}` | `{display_name?, email?, status?, is_root?}` (хотя бы одно поле) | `{ok, account}`; пустое тело/неверный `status` — `400`; нет аккаунта — `404`; дубликат email — `409`; попытка отключить/разжаловать последний активный root — `409` |
| `POST /platform/accounts/{account_id}/password` | `{password?}`; пусто/`null` — сгенерировать | `{ok, generated, sessions_revoked:true}` + `password` только если `generated=true`; `Cache-Control: no-store`; политика — `400`; нет аккаунта — `404` |
| `GET /platform/accounts/{account_id}/identities` | — | `{ok, items:[identity…]}`; нет аккаунта — `404` |
| `POST /platform/accounts/{account_id}/identities` | `{provider, subject, email?, email_verified?}` | `{ok, identity}`; невалидные поля — `400`; дубликат `(provider, subject)` — `409`; нет аккаунта — `404` |
| `DELETE /platform/accounts/{account_id}/identities/{identity_id}` | — | `{ok, unlinked:true}`; identity не найдена у аккаунта — `404` |
| `GET /platform/accounts/{account_id}/sessions` | — | `{ok, items:[активные сессии]}`; нет аккаунта — `404` |
| `DELETE /platform/accounts/{account_id}/sessions` | — | `{ok, revoked:N}` — отзывает все сессии аккаунта; нет аккаунта — `404` |
| `DELETE /platform/accounts/{account_id}/sessions/{session_id}` | — | `{ok, revoked:true}`; нет активной сессии у аккаунта — `404` |

Детали:

- `email` при создании и в `PATCH` нормализуется; пустая строка очищает
  e-mail (`NULL`). Уникальность обеспечивает частичный уникальный индекс
  (SQLite `ux_platform_account_email`, PostgreSQL — такой же частичный
  индекс): дубликат непустого e-mail — `409`.
- `is_root=true` при создании/`PATCH` ставит `root_source='local'`;
  `is_root=false` очищает `root_source`.
- При `status='disabled'` все активные сессии аккаунта отзываются, а
  успешный вход по паролю становится невозможен (унифицированный `401`);
  запись `account_disable` и (если были сессии) `session_revoke_all`
  пишутся в аудит. Включение — `account_enable`.
- Защита последнего root: `_last_root_guard` не даёт отключить или
  разжаловать активный root-аккаунт, если после изменения не останется ни
  одного `platform_account.is_root=1 AND status='active'` с активным
  профилем. Ответ — `409 cannot disable or demote the last active root
  account`. (Профиль последнего root защищён отдельно:
  `PATCH /platform/profiles/{slug}` с `status=disabled` даёт `409 cannot
  disable the profile of the last active root account`.) Ручного обхода
  через API нет; CLI имеет `--force`.
- `POST .../password`: при указанном пароле проверяется политика; при пустом
  значении генерируется пароль (показывается один раз в ответе). Все сессии
  аккаунта отзываются (включая текущие), новый пароль сохраняется как PHC
  Argon2id; сырой пароль в БД и аудит не пишется.
- `POST .../identities`: `email` сохраняется только при `email_verified=true`
  (иначе в `platform_identity.email` пишется `''`); `provider` нормализуется
  к нижнему регистру и проверяется шаблоном; `subject` — 1…255 символов без
  управляющих.
- Список сессий в админ-API — только активные (как и `GET
  /ui/auth/sessions`); хеши и IP не возвращаются.

### Аудит входов

| Метод и путь | Параметры | Ответ и ошибки |
|---|---|---|
| `GET /platform/auth/events` | `limit?` (1…500, по умолчанию 100), `kind?` (`[a-z0-9_]{1,48}`), `account_id?` (>=1; совпадение с `account_id` **или** `actor_account_id`), `before_id?` (>=1; ключ keyset-пагинации), `provider?` (`[a-z0-9][a-z0-9_.-]{0,31}`) | `{ok, items:[event…], limit}`; неверные `kind`/`provider` — `400`, `limit` вне диапазона — `422`; сортировка `id DESC` |

Событие в выдаче: `id`, `created_at`, `kind`, `account_id`,
`actor_account_id` (поле есть; текущие обработчики его не заполняют — `null`),
`actor_name`, `provider`, `subject`, `detail`, `ip_hash`, `user_agent`.
`rate_key` хранится в БД, но в API не отдаётся. Подробнее об аудите и его
событиях — ниже.

### Правила групп (group map)

| Метод и путь | Тело / параметры | Ответ и ошибки |
|---|---|---|
| `GET /platform/group-map` | `provider?` | `{ok, items:[…]}`; невалидный provider — `400` |
| `POST /platform/group-map` | `{provider, group_name, team_slug?, role?, grant_root?, enabled?}` | `{ok, item}`; дубликат `(provider, group_name, team_slug)` — `409`; невалидные поля или нет ни `team_slug`, ни `grant_root=true` — `400`; указан несуществующий `team_slug` — `404` |
| `PATCH /platform/group-map/{map_id}` | `{group_name?, team_slug?, role?, grant_root?, enabled?}` (хотя бы одно) | `{ok, item}`; нет правила — `404`; пустое тело/невалидные поля — `400`; дубликат — `409`; несуществующая команда — `404` |
| `DELETE /platform/group-map/{map_id}` | — | `{ok, deleted:true}`; нет правила — `404` |

Ограничения полей: `provider` — `[a-z0-9][a-z0-9_.-]{0,31}` (нижний регистр;
при `PATCH` не меняется), `group_name` — 1…255 символов (пробелы
схлопываются, управляющие запрещены), `team_slug` — `[a-z][a-z0-9_]{1,29}`
или пусто (при указании команда должна существовать), `role` —
`reader|editor|admin`, `grant_root`/`enabled` — bool. Если `team_slug` пуст,
`grant_root` обязан быть `true` (правило только для выдачи root). Все
изменения пишутся в аудит: `group_map_create`, `group_map_update`,
`group_map_delete`.

## CLI `scripts/auth_admin.py`

Скрипт работает напрямую с default-хранилищем (SQLite или PostgreSQL) теми же
`ANAMNESIS_*` переменными, что и сервис. Нужен для первого root-аккаунта,
«запертого» администратора или когда админ-API недоступен. Перед запуском
задайте окружение (или укажите файл через `ANAMNESIS_ENV_FILE`):

```bash
export ANAMNESIS_ENV_FILE=/etc/anamnesis/anamnesis.env
python3 scripts/auth_admin.py bootstrap --username admin
```

`ANAMNESIS_ENV_FILE` читается до импорта `anamnesis`: строки `KEY=VALUE` (с
опциональным `export ` и кавычками), только ключи `ANAMNESIS_*`; уже заданные
переменные окружения не перезаписываются (`setdefault`). Путь к файлу —
в `ANAMNESIS_ENV_FILE`. Скрипт не требует токена; вместо него используется
локальный доступ к БД.

| Команда | Параметры | Что делает |
|---|---|---|
| `bootstrap` | `--username`, `--email?`, `--display-name?`, `--password?`, `--password-stdin?`, `--force?` | Создаёт первый локальный root-аккаунт (`root_source='local'`), его профиль/store `u_<slug>`; пишет аудит `account_create` и `root_grant` с `actor_name='cli'`. Если root уже существует — ошибка (код 2), кроме `--force` |
| `account create` | `--username`, `--email?`, `--display-name?`, `--password?`, `--password-stdin?`, `--generate?`, `--no-password?`, `--root?` | Создаёт локальный аккаунт (опционально root) и store профиля; аудит `account_create` (+ `root_grant`, если root). `--no-password` — аккаунт только для OIDC |
| `account list` | `--json?` | Список аккаунтов (до 500); `--json` — массив публичных словарей без `password_hash` |
| `account passwd` | `--username`, `--password?`, `--password-stdin?`, `--generate?` | Меняет/сбрасывает пароль и отзывает **все** сессии аккаунта; аудит `password_reset` |
| `account disable` / `account enable` | `--username`, `--force?` | Меняет `status`, пишет аудит `account_disable`/`account_enable`; при отключении дополнительно `session_revoke_all`. Последний активный root защищён (код 2) без `--force` |
| `root grant` / `root revoke` | `--username`, `--force?` | Выдаёт (`root_source='local'`) или снимает root; аудит `root_grant`/`root_revoke`; последний активный root защищён без `--force` |
| `identity link` | `--username`, `--provider`, `--subject`, `--email?`, `--email-verified?` | Привязывает OIDC identity к аккаунту; аудит `identity_link` |
| `identity unlink` | `--username`, `--provider`, `--subject` | Отвязывает identity этого аккаунта; аудит `identity_unlink` |
| `sessions list` | `--username`, `--json?` | Активные сессии аккаунта |
| `sessions revoke` | `--username`, `--session-id?` | Отзывает одну сессию (`--session-id`) или все сессии аккаунта; аудит `session_revoke`/`session_revoke_all` |

Пароль в CLI:

- `--password` виден в списке процессов — не рекомендуется; `--password-stdin`
  читает одну строку из stdin; `--generate` (есть у `account create` и
  `account passwd`, у `bootstrap` его нет) генерирует пароль;
- в интерактивном терминале без флагов пароль запрашивается дважды
  (`getpass`); пустой ввод в `bootstrap`/`passwd` — ошибка, в `account
  create` — аккаунт без пароля;
- в неинтерактивном режиме без флагов: `bootstrap` и `passwd` генерируют
  пароль, `account create` создаёт аккаунт без пароля (только OIDC);
- сгенерированный пароль печатается один раз строкой
  `Пароль (показывается один раз): …`; заданный пользователем пароль не
  печатается.

Служебные детали: команды вызывают `init_db()` (применяют миграции, включая
новые таблицы и `platform_member.source`), работают через `_control_conn()`
(default store), ошибки печатают в stderr и возвращают код 2, прерывание
(Ctrl-C) — 130. Пароль-политика та же, что у API. Удаления аккаунта в CLI
нет. Для обычной работы предпочтительнее админ-API с root-токеном; CLI — для
bootstrap/восстановления доступа.

## Аудит

Все события безопасности пишутся в `platform_auth_event` (default-хранилище)
через `auth.audit_event`. Поля: `created_at`, `kind`, `account_id`,
`actor_account_id`, `actor_name`, `provider`, `subject`, `detail`, `rate_key`,
`ip_hash`, `user_agent`; значения обрезаются (kind 48, actor_name 128,
provider 64, subject 255, detail 500, rate_key 128, ip_hash 64, user_agent
255). В БД не попадают пароли, токены сессий/CSRF, `code`, `code_verifier`,
`access_token` и `client_secret`; IP хранится только как SHA-256, e-mail
субъекта — только если подтверждён (identity), аудит содержит `subject`
(логин или OIDC `sub`), а не текст ошибок провайдера.

Виды событий:

| Группа | `kind` |
|---|---|
| Вход | `login_ok`, `login_fail`, `login_locked`, `oidc_start`, `oidc_login_ok`, `oidc_fail` |
| Выход и сессии | `logout`, `logout_all`, `session_revoke`, `session_revoke_all` |
| Пароль | `password_change_ok`, `password_change_fail`, `password_reset` |
| Аккаунты | `account_create`, `account_update`, `account_disable`, `account_enable` |
| Root | `root_grant`, `root_revoke` |
| Identity | `identity_link`, `identity_unlink` |
| Группы | `group_sync`, `group_map_create`, `group_map_update`, `group_map_delete` |

`actor_name` — `username` для самостоятельных действий, `oidc:<provider>` для
OIDC-событий, `cli` для CLI, `legacy-token` или `token:<id>` для админ-API.
При отказе входа `login_fail.detail` = `invalid` или `disabled`; успешный
локальный вход — `login_ok.detail='local'`; OIDC-вход — `created`/`linked`/
`login`; причины `oidc_fail` — коды ошибок/`state_mismatch`/`idp_denied`/
`missing_code`/`not_allowed`/`not_provisioned` и т. д. Просмотр — только
root-токеном через `GET /platform/auth/events`; API удаления событий и
настраиваемого срока хранения в этом этапе нет. `platform_auth_flow` старые
потоки (старше суток) удаляются при старте с включённым UI.

## Хранение и миграция

Новые таблицы создаются аддитивно в default/`public` (`CREATE TABLE IF NOT
EXISTS`) и в SQLite, и в PostgreSQL (схема v4):

- `platform_account` — аккаунты (уникальные `username`, `profile_slug`,
  частичный уникальный `email`);
- `platform_identity` — внешние/локальные identity, уникальная пара
  `(provider, subject)`;
- `platform_session` — серверные сессии (только хеши токена/CSRF, `ip_hash`,
  `user_agent`, сроки, `revoked_at`);
- `platform_auth_event` — аудит (индексы по `created_at`, `account_id`,
  `rate_key`, `kind`);
- `platform_auth_flow` — одноразовые OIDC-потоки (`state_hash`, PKCE
  `code_verifier`, `redirect_uri`, `next_path`, сроки, `used_at`);
- `platform_group_map` — правила групп (уникальная тройка `provider,
  group_name, team_slug`).

В `platform_member` добавлена колонка `source TEXT NOT NULL DEFAULT 'manual'`;
миграция существующих SQLite-баз идемпотентна (`ALTER TABLE … ADD COLUMN`,
старые назначения становятся `manual`), PostgreSQL v3→v4 добавляет колонку
`IF NOT EXISTS` и новые таблицы/индексы. Подробные DDL, индексы и порядок
обновления — в [storage.md](storage.md), [postgres.md](postgres.md) и
[update.md](update.md). Для локального входа нужна зависимость `argon2-cffi`
(см. `requirements.txt`, `requirements-auth.txt`); при её отсутствии
локальные пароли не проверяются, а `GET /ui/auth/methods` показывает
`local=false`.

## `/health`

`GET /health` доступен без токена и не содержит имён аккаунтов и секретов
(поле `db` с путём/адресом БД было и раньше — учитывайте это при публикации
health наружу). Поля этапа 3 (подробнее — [api.md](api.md)):

- `ui_enabled` — включён ли `ANAMNESIS_UI=1` (дублируется в `auth.ui_enabled`);
- `auth.local` — есть ли хотя бы один аккаунт с паролем **и** доступен ли
  `argon2-cffi`;
- `auth.oidc` — корректно ли настроен OIDC; `auth.oidc_provider` — имя
  провайдера (пустая строка, если OIDC выключен); при ошибке конфигурации
  `auth.oidc=false` и `auth.oidc_error="invalid_configuration"`;
- `auth.break_glass` — задан ли непустой legacy `ANAMNESIS_TOKEN`.

## Ограничения этапа 3

- Только JSON-API входа; HTML/JS-страницы `/ui` и защищённые `/ui/api/*` —
  этап 5. `/ui/auth/session` — единственный способ узнать текущую сессию.
- Нет самостоятельной регистрации (кроме `AUTO_CREATE=1` с доменами/группами),
  нет восстановления пароля по e-mail, MFA, смены e-mail из консоли,
  удаления аккаунта через API/CLI, массового отзыва сессий по расписанию.
- OIDC: проверяется только userinfo; ID-token не запрашивается и не
  проверяется (подпись, `aud`, `nonce`, срок не валидируются). Нет
  RP-initiated logout, back-channel logout, refresh-токенов и фоновой
  синхронизации групп — членства/root обновляются при OIDC-входе.
- `ALLOWED_DOMAINS`/`ALLOWED_GROUPS` ограничивают только автосоздание;
  уже привязанные identity и ручные аккаунты входят без этой проверки.
- Сессии привязаны к БД; отзыв действует со следующего запроса. Лимит
  неудачных входов — по паре `username`+IP (не глобально по аккаунту) и
  считает только события в окне; `ANAMNESIS_TRUSTED_PROXY=1` доверяет
  `X-Forwarded-For` и допустим только за контролируемым прокси.
- Root-аккаунты `platform_account.is_root` нужны для модели прав консоли
  (например, выбора любой команды сессией) и защищаются guard'ом; доступ к
  админ-API аутентификации они **не** дают — туда нужен именно root-токен.
