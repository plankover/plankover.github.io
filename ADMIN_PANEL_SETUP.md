# Админ-панель План «Ковер»

## Что уже подготовлено в репозитории

- `admin/index.html` — интерфейс панели: обзор, ручное добавление и снятие ограничений, мониторинг Actions, журнал.
- `admin-api/src/index.js` — Cloudflare Worker: GitHub OAuth, серверная сессия, проверка одного разрешённого GitHub login, GitHub App installation token, запись ручных корректировок, запуск сборщика.
- `admin-api/schema.sql` — D1 audit log.
- `admin-api/wrangler.toml` — конфигурационный шаблон.

**Панель пока не опубликована и API не развёрнуты.** Нужны настройки в Cloudflare и создание GitHub OAuth App + GitHub App. До этого момента никаких секретов или токенов в репозитории нет.

## Схема

`GitHub OAuth → Cloudflare Worker → проверка ADMIN_GITHUB_LOGIN → signed HttpOnly session`

Worker использует отдельное GitHub App installation token, ограниченное одним репозиторием. Браузер никогда не получает GitHub token или private key. Ручные изменения хранятся в `data/admin-overrides.json`, отдельно от Telegram-истории; сборщик применяет их при каждом запуске. Все операции пишутся в D1.

## 1. Создать GitHub OAuth App

GitHub → Settings → Developer settings → OAuth Apps → New OAuth App:

- Application name: `Plan Kover Admin`
- Homepage URL: `https://plankover.github.io/`
- Authorization callback URL: Worker URL + `/auth/callback` (после первого создания Worker)
- Скопировать Client ID; Client Secret добавить только в Cloudflare Worker secret.

OAuth используется только для подтверждения личности. Сервер сверяет GitHub login с `ADMIN_GITHUB_LOGIN`; произвольный GitHub аккаунт не получит доступ.

## 2. Создать GitHub App для операций с репозиторием

GitHub → Settings → Developer settings → GitHub Apps → New GitHub App:

- Name: `Plan Kover Admin API`
- Homepage URL: `https://plankover.github.io/`
- Webhook: отключить (не требуется).
- Repository permissions:
  - Contents: Read and write
  - Actions: Read and write
  - Metadata: Read-only
- Установить App только на `plankover/plankover.github.io`.
- Сохранить App ID, Installation ID и private key. Private key хранить только как Cloudflare secret.

Это отделяет вход пользователя от прав записи в репозиторий.

## 3. Развернуть Worker и D1

Нужен Cloudflare account. В папке `admin-api`:

1. Установить Wrangler: `npm install -g wrangler`.
2. Войти: `wrangler login`.
3. Создать БД: `wrangler d1 create plankover-admin`; перенести полученный database_id в `wrangler.toml`.
4. Выполнить схему: `wrangler d1 execute plankover-admin --file=schema.sql`.
5. Заполнить переменные в `wrangler.toml`: Worker URL/callback, разрешённый GitHub login, App ID, Installation ID, OAuth Client ID.
6. Добавить секреты командами:
   - `wrangler secret put OAUTH_CLIENT_SECRET`
   - `wrangler secret put SESSION_SECRET` (длинное случайное значение)
   - `wrangler secret put GITHUB_APP_PRIVATE_KEY` (содержимое PEM private key)
7. Развернуть: `wrangler deploy`.
8. После получения Worker URL вписать его вместо `REPLACE_WITH_WORKER.workers.dev` в `admin/index.html` и опубликовать commit. Callback URL в OAuth App должен точно совпадать с Worker URL + `/auth/callback`.

## 4. Важные замечания перед включением записи

- Не публиковать Worker до создания D1 и секретов.
- Не помещать PAT, OAuth client secret, GitHub App private key или session secret в HTML, GitHub repository или чат.
- Первым этапом панель управляет ручным слоем поверх Telegram-данных; она не переписывает сообщения канала и не редактирует исходный parser.
- Удаление вручную снятого ограничения возможно удалением соответствующего override из файла; UI для управления историей корректировок можно расширить следующим шагом.
- Перед реальным использованием нужно проверить ручное добавление/снятие на тестовом объекте и проверить конфликт ручных правок с новыми сообщениями Telegram.


## 5. Cloudflare Workers Builds

The Worker is deployed from the `admin-api` directory of the `main` branch.

- Build command: `npm install`
- Deploy command: `npx wrangler deploy`
- Preview builds: disabled
- Preview command: empty
- Cloudflare-managed secrets remain configured in the Worker environment and must not be committed to this repository.

After connecting the repository in Cloudflare Workers Builds, a new commit on `main` starts the first deployment. Verify the build result in Cloudflare before testing OAuth or using the admin panel.
