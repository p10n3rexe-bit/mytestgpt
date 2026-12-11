# Cube LLM

Telegram-бот для школьных заданий 1–11 классов по программе Беларуси. Принимает текст, фото, альбомы и ответы на сообщения в разрешённых группах. Панель Cube Control Center находится на пути `/admin`.

## Локальный запуск

Нужны Python 3.12, Node.js для установки KaTeX и Chromium с работающей песочницей Linux. Пустая конфигурация позволяет проверить HTTP-сервис без обращений к Telegram и AI.

```sh
git clone https://github.com/p10n3rexe-bit/mytestgpt.git
cd mytestgpt
python3.12 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
npm ci --ignore-scripts
cp .env.example .env
mkdir -p data
DATA_DIR="$PWD/data" CHROMIUM_PATH=/usr/bin/chromium PORT=8080 python -m cube.app
```

```sh
curl -fsS http://127.0.0.1:8080/health
python -m pytest -q
ruff check cube tests
python -m compileall -q cube
PYTHONPATH=. CHROMIUM_PATH=/usr/bin/chromium python tests/render_fixture.py /tmp/cube-render
docker build -t mytestgpt:local .
docker run --rm -p 8080:8080 -v cube_data:/app/data mytestgpt:local
```

Для запуска с ботом передайте `--env-file .env` контейнеру. Убедитесь, что на том может писать UID 10001. Запускайте один экземпляр с одним потребителем polling. `/health` проверяет приложение и SQLite. Состояние Telegram и AI проверяйте отдельно.

## BotFather и Telegram

1. Создайте Cube LLM через `/newbot` в BotFather и сохраните токен в секрет `BOT_TOKEN`.
2. Внесите реальные числовые ID групп в `chat_id_N` и классы 7–11 в соответствующие `chat_grade_N`. Пропуски в суффиксах допустимы. Классы 1–6 доступны как содержание задания внутри разрешённых групп.
3. Заполните `MAIN_CHANNEL_ID` / `MAIN_CHANNEL_URL` и `GRADE_N_CHANNEL_ID` / `GRADE_N_CHANNEL_URL` для классов 7–11. ID принимаются в числовом виде. Используйте ссылки `https://t.me/…` и держите приватные приглашения в окружении. Добавьте бота администратором в каждый нужный канал для `getChatMember`.
4. Проверьте доставку обычного упоминания `@username` в каждой группе. Если Privacy Mode мешает доставке, измените его через `/setprivacy` и при необходимости добавьте бота в группу заново. Проверка Telegram entities, whitelist и типа чата выполняется в приложении.
5. Для панели настройте Telegram Login в BotFather. Разрешите HTTPS origin и точный callback `https://ваш-домен/admin/callback`. Задайте `PUBLIC_BASE_URL` без пути, `TELEGRAM_LOGIN_CLIENT_ID`, `TELEGRAM_LOGIN_CLIENT_SECRET`, `ADMIN_TELEGRAM_IDS` через запятую, случайный `SESSION_SECRET` длиной от 32 символов и отдельный `KEY_ENCRYPTION_SECRET` в формате Base64 от 32 случайных байтов. Вход запрашивает scope `openid`. Для ротации мастер-ключа выгрузите резервную копию, удалите сохранённые ключи из панели, замените секрет и внесите ключи заново. Храните старый ключ отдельно, пока нужна старая резервная копия.

```sh
python -c 'import secrets; print(secrets.token_urlsafe(48))'
python -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'
```

Изменения списка групп, классов и каналов вступают в силу после пересоздания контейнера. После исчерпания общего суточного ответа кнопка проверяет членство и просит повторить упоминание. `DAILY_QUOTA_TIMEZONE` по умолчанию `Europe/Minsk`. Неопределённый исход Telegram сохраняется для ручной сверки. В панели отметьте задание доставленным только после проверки всех частей в чате.

## GitHub и Bothost

Подключите публичный репозиторий `mytestgpt` к своему проекту Bothost и выберите сборку через корневой `Dockerfile`. Задайте рабочие переменные в панели хостинга. Приложение использует предоставленный `PORT` и слушает на `0.0.0.0`. Укажите персистентный каталог `DATA_DIR`, обычно `/app/data`, и подключите HTTPS-домен к порту контейнера. Сверьте доступный объём диска в своём аккаунте. Начальная настройка `STORAGE_LIMIT_BYTES=10000000000` задаёт прикладной предел в байтах.

При обновлении дождитесь остановки предыдущего контейнера и сохраните тот же диск. После обновления проверьте `/health` и одно синтетическое обращение в разрешённой группе. Не добавляйте `.env`, базы, логи и пользовательские вложения в Git.

- [Bothost · переменные](https://bothost.ru/docs/environment-variables)
- [Bothost · хранилище](https://bothost.ru/docs/database-storage)
- [Bothost · домены и порты](https://bothost.ru/docs/domains-and-ports)
- [Bothost · начало работы](https://bothost.ru/docs/getting-started)
- [Telegram Bot API](https://core.telegram.org/bots/api)
- [Telegram Login](https://core.telegram.org/bots/telegram-login)

## Модели и бюджет

Для SenseNova задайте ключ и адрес для своего региона. В опубликованном примере указан `https://token.sensenova.cn/v1` и `sensenova-6.8-flash-lite`. Добавляйте другой официально подтверждённый hostname в `SENSENOVA_ALLOWED_HOSTS` только после проверки. Для содержательной проверки платных ответов нужен рабочий ключ SenseNova в окружении. Ключи можно внести через панель, объединяя ключи общей квоты одинаковым значением `account`. Включайте `independent_pools` только для ресурсов, которым провайдер разрешает независимое использование. После 429 сохраняется блокировка группы с учётом Retry-After. Точные остатки квот кабинета эта версия не определяет.

Для Relay.fast укажите `RELAY_API_KEY`. Модели по умолчанию запрещены. В панели добавьте подтверждённые ID из каталога, отметьте Vision при подтверждённой поддержке и заполните условия допуска по фактическим проверочным заданиям. Значение `upper_request_micros` вводится владельцем и должно покрывать всю операцию, включая фото, выход и reasoning. Пример структуры без действительного ID или тарифа:

```json
{
  "id": "candidate-id",
  "enabled": false,
  "vision": false,
  "verified_at": "2099-01-01",
  "evidence": "Замените на источник цены и результаты проверочных заданий",
  "upper_request_micros": 1,
  "max_input_bytes": 1000,
  "max_output_tokens": 2000,
  "verified_difficulty": {}
}
```

Общий предел — $10 за календарный месяц. Уменьшить его можно через `MONTHLY_BUDGET_USD` или `budget_micros` в панели. `APP_TIMEZONE` задаёт границу месяца. Оценочные и неопределённые операции сохраняют резерв. При изменении цены обновите разрешённые модели до следующих вызовов. Платная генерация изображений отсутствует. Для её включения требуется утверждённая модель и лимит для географии и черчения.

- [SenseNova API](https://github.com/OpenSenseNova/SenseNova6.8/blob/main/API.md)
- [SenseNova · актуальный план](https://www.sensenova.ai/token-plan)
- [Relay.fast · интеграция](https://relay.fast/ru/integrations/open-webui)
- [Relay.fast · цены](https://relay.fast/pricing)

## Данные и резервная копия

SQLite хранит служебное состояние и решения в разных таблицах. Исходные байты фото используются в памяти. Метаданные задачи и результат удаляются из строки после завершения. Непроверенные результаты можно сохранять на просмотр через `capture_for_review`, по умолчанию настройка выключена. Перед утверждением удалите персональные данные из решения. Кэш выдаёт только утверждённые совпадения. Текстовая подпись участвует в хэше вместе с фотографиями.

Создайте согласованный снимок SQLite за пределами публичного репозитория и храните его с ограниченным доступом:

```sh
DATA_DIR="$PWD/data" python -m cube.backup /secure/path/cube-backup.sqlite3
```

Для восстановления остановите контейнер, сохраните текущий каталог данных, положите проверенный снимок как `cube.sqlite3` в чистый персистентный каталог и восстановите мастер-ключ отдельно. Проверьте health и конфигурацию до запуска обработки. Прогресс и резерв сохраняются при неопределённой отправке. Задания с готовым сохранённым результатом возобновляются с этапа доставки, если его исход ещё не мог стать неопределённым.

Текущее покрытие требований и непроверенные сценарии приведены в [отчёте](REPORT.md).
