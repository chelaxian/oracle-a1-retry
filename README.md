# OCI A1 Boot Volume Retry — мультистрановой

Переносимый набор сервисов для восстановления OCI Ampere A1 из boot volume, когда Console возвращает `Out of capacity`. Каждая страна/тенант — свой независимый ретрай-воркер (`oracle-instance-retry@<country>.service`), а единый Telegram-бот с командой `/status` показывает сводку по всем странам сразу.

Сервис не обходит квоты: для Always Free настройка рассчитана на суммарные `2 OCPU / 12 GB` на арендатора.

## Возможности

- запуск `VM.Standard.A1.Flex` из конкретного boot volume, отдельно на каждую страну/тенант;
- получение AD, compartment, subnet и настроек VNIC из очищенного HAR;
- повтор только при временных ошибках capacity, с **адаптивным интервалом опроса** на страну (см. ниже);
- остановка при ошибках прав или конфигурации; при неоднозначной ошибке запуска воркер сначала проверяет OCI API на уже созданную A1 ВМ;
- `retry-status.json` на страну: запросы, успехи, ошибки, последний ответ, дата первого запроса, счётчик ошибок по типу кода (`InternalError`, `TooManyRequests`, `LimitExceeded` и т.д.), текущий адаптивный интервал и измеренный безопасный минимум;
- один Telegram-бот на всех: `/status`, `/status uk`, `/status it`, `/status fr`, `/status uae`, `/status all`, `/restart <country|all>`, `/reset <country|all>`; статус сам запрашивает OCI и показывает число ВМ в тенанте и число A1;
- одноразовое немедленное Telegram-уведомление при обнаружении новой A1 ВМ воркером; факт доставки хранится в state-файле страны, поэтому дублей нет;
- HTML-форматирование ответа бота (жирный, код, счётчик дней работы), время везде московское (МСК, UTC+3);
- ежедневная сводка по всем странам в Telegram в 9:00 (Europe/Istanbul);
- уже развёрнуты все 4 страны: UK, IT, FR, UAE — все под одним общим Telegram-ботом;
- на будущие новые страны бот не упадёт: отсутствующий runtime-каталог он просто пропускает.

## Адаптивный интервал опроса (rate-limit tuning)

Вместо фиксированного `REQUEST_WAIT_TIME_SECS` каждый воркер сам подстраивает интервал между попытками, отдельно для каждой страны/тенанта:

1. Старт — интервал равен `REQUEST_WAIT_TIME_SECS` (по умолчанию 60 сек).
2. При ошибке `TooManyRequests` интервал увеличивается на 1 секунду — воркер слишком часто дёргает API для этого тенанта.
3. При 3 подряд ошибках любого другого типа (например `InternalError: Out of host capacity`) без единой `TooManyRequests` между ними интервал уменьшается на 1 секунду — проверяем, можно ли опрашивать чаще.
4. Как только после снижения интервала снова прилетает `TooManyRequests`, предыдущее (более длинное) значение интервала фиксируется как **измеренный безопасный минимум** для этого тенанта — ниже него интервал больше никогда не опускается.
5. Состояние (`waitState`) хранится в `retry-status.json` и переживает перезапуски процесса — обучение продолжается, а не начинается заново.

Со временем для каждого сервера/тенанта естественным образом находится минимальный безопасный интервал опроса, при котором `TooManyRequests` не возникает.

Команды бота для управления этим механизмом:

- `/restart <country|all>` — перезапускает systemd-сервис ретрая. Интервал сбрасывается до дефолта (`REQUEST_WAIT_TIME_SECS`, но не ниже уже найденного безопасного минимума) и подбор начинается заново.
- `/reset <country|all>` — сбрасывает интервал до дефолта **без** перезапуска сервиса; новое значение подхватывается на следующем цикле ретрая. Найденный безопасный минимум при этом не теряется.

## Архитектура на сервере

```text
/opt/oracle-instance-retry/
├── source/                         # общий код, один на все страны
│   ├── main.py                     # OCI retry worker
│   ├── retry_status.py             # счётчики и последнее сообщение
│   ├── telegram_status_bot.py      # Telegram bot (мультистрановой)
│   ├── requirements.txt
│   └── .venv/                      # общее виртуальное окружение
└── runtime/
    ├── telegram_bot_token          # токен бота (один на всех)
    ├── telegram.env                # TELEGRAM_ALLOWED_CHAT_IDS, DAILY_SUMMARY_HOUR_UTC
    ├── uk/
    │   ├── oci_config
    │   ├── oci_api_private_key.pem
    │   ├── instance_ssh_key.pub
    │   ├── oci.env
    │   └── retry-status.json       # создаётся автоматически
    ├── it/
    │   └── ...та же структура...
    ├── fr/                         # той же структуры
    └── uae/                        # той же структуры
```

Каждая страна = отдельный экземпляр systemd-юнита `oracle-instance-retry@<country>.service`, использующий общий шаблон `oracle-instance-retry@.service`. Бот работает одним процессом `oracle-instance-telegram.service`, сканирует `runtime/*/retry-status.json` и подставляет только то, что реально развёрнуто.

## Безопасность

Никогда не коммитьте приватный OCI key, Telegram token, HAR с cookie/Authorization, `oci_config`, `oci.env`, `telegram.env` или каталоги `.deploy-*`/`runtime`. Они исключены через `.gitignore`.

Нужен именно **API signing key**, а не OCI auth token и не personal access token.

Чтобы исключить страну из сводок и команд бота, создайте файл `.retry-disabled` в каталоге `runtime/<country>/`. Этот файл не останавливает службу повторов. После успешного создания ВМ отдельно остановите службу и отключите её автозапуск, например `sudo systemctl disable --now oracle-instance-retry@uk.service`. Чтобы вернуть страну в бот, удалите `.retry-disabled` и при необходимости снова включите службу.
## Подготовка секретов для новой страны (на локальном ПК)

Создайте отдельную папку с секретами для каждой страны (например `C:\Users\...\ORACLE\IT`):

| Файл | Содержимое |
| --- | --- |
| `cloud.oracle.com.har` | Очищенный HAR запроса `POST /20160918/instances` для нужного тенанта/региона. |
| Файл с превью конфига (например `Fingerprint.txt`) | **Configuration file preview** из Oracle Console: `[DEFAULT]`, `user`, `fingerprint`, `tenancy`, `region`, `key_file`. |
| `*.pem` (приватный ключ) | Приватный OCI API signing key. |
| `*.pub` | Public SSH key для новой ВМ. |
| `TG_TOKEN.txt` | Токен BotFather (нужен только один раз, для первой страны — бот общий). |

### Точный путь для создания OCI API-ключа

1. Откройте [cloud.oracle.com](https://cloud.oracle.com) → иконка профиля в правом верхнем углу.
2. **My profile** (или **User settings**).
3. В левом меню раздел **Resources** → **API keys**.
4. Кнопка **Add API key**.
5. Выберите **Generate API key pair** → **Download private key** (обязательно, публичный можно не скачивать — Oracle сохранит его сам).
6. Нажмите **Add**.
7. Oracle покажет **Configuration file preview** — это и есть файл с `[DEFAULT]`/`user`/`fingerprint`/`tenancy`/`region`. Скопируйте текст целиком в файл на диске.

Прямая ссылка (для уже открытого домена): `https://cloud.oracle.com/identity/domains/my-profile/api-keys`.

### Сборка закрытой папки .deploy-<country>

```powershell
python .\prepare_deployment.py `
  --country it `
  --har C:\path\to\secrets\IT\cloud.oracle.com.har `
  --config-preview C:\path\to\secrets\IT\Fingerprint.txt `
  --private-key C:\path\to\secrets\IT\oci_api_private_key.pem `
  --ssh-public-key C:\path\to\secrets\IT\instance_ssh_key.pub
```

В `.deploy-it/` появятся `oci_config`, `oci_api_private_key.pem`, `instance_ssh_key.pub` и `oci.env`, уже настроенные на путь `/opt/oracle-instance-retry/runtime/it/...`. Не передавайте эту папку через Git — она в `.gitignore`.

## Развёртывание новой страны на Ubuntu-сервере

Нужны root-доступ по SSH, Python 3.10+ и Git. Общий код (`source/`) разворачивается один раз, дальше для каждой новой страны нужно только добавить runtime-каталог и включить юнит.

### Первый запуск на сервере (один раз для всего проекта)

```bash
git clone https://github.com/YOUR_ACCOUNT/oracle-a1-retry.git
cd oracle-a1-retry
sudo install -d -m 700 /opt/oracle-instance-retry/runtime
sudo install -d -m 755 /opt/oracle-instance-retry/source
sudo cp main.py retry_status.py oci_inventory.py telegram_status_bot.py requirements.txt /opt/oracle-instance-retry/source/
sudo python3 -m venv /opt/oracle-instance-retry/source/.venv
sudo /opt/oracle-instance-retry/source/.venv/bin/pip install -r /opt/oracle-instance-retry/source/requirements.txt

# Telegram bot token — один на все страны
sudo cp .deploy-it/../telegram_bot_token /opt/oracle-instance-retry/runtime/telegram_bot_token 2>/dev/null || true
printf 'TELEGRAM_ALLOWED_CHAT_IDS=YOUR_CHAT_ID\nDAILY_SUMMARY_HOUR_UTC=6\n' | sudo tee /opt/oracle-instance-retry/runtime/telegram.env
sudo chmod 600 /opt/oracle-instance-retry/runtime/telegram_bot_token /opt/oracle-instance-retry/runtime/telegram.env

sudo cp oracle-instance-retry@.service oracle-instance-telegram.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now oracle-instance-telegram.service
```

`DAILY_SUMMARY_HOUR_UTC=6` соответствует 9:00 по Europe/Istanbul (UTC+3, без перехода на летнее время).

### Добавление каждой новой страны (uk, it, fr, uae, ...)

```bash
sudo install -d -m 700 /opt/oracle-instance-retry/runtime/<country>
sudo cp .deploy-<country>/oci_config .deploy-<country>/oci_api_private_key.pem \
        .deploy-<country>/instance_ssh_key.pub .deploy-<country>/oci.env \
        /opt/oracle-instance-retry/runtime/<country>/
sudo chmod 600 /opt/oracle-instance-retry/runtime/<country>/{oci_config,oci_api_private_key.pem,oci.env}
sudo chmod 644 /opt/oracle-instance-retry/runtime/<country>/instance_ssh_key.pub

sudo systemctl enable --now oracle-instance-retry@<country>.service
```

Бот подхватит новую страну автоматически — как только в `runtime/<country>/` появится `retry-status.json` (создаётся сразу после первого запроса воркера), `/status <country>` и `/status all` начнут её показывать.

Если Telegram не нужен вовсе, не включайте `oracle-instance-telegram.service`.

## Telegram

После первого запуска бота отправьте ему `/id` и получите свой числовой `chat ID`. Добавьте его в `/opt/oracle-instance-retry/runtime/telegram.env`:

```text
TELEGRAM_ALLOWED_CHAT_IDS=123456789
```

Для нескольких пользователей — через запятую. После изменения перезапустите бота:

```bash
sudo systemctl restart oracle-instance-telegram.service
```

### Команды

| Команда | Что делает |
| --- | --- |
| `/id` | Показать chat ID для настройки allowlist. |
| `/status` или `/status all` | Сводка по всем развёрнутым странам. |
| `/status uk` | Статус только по UK. |
| `/status it` | Статус только по IT. |
| `/status fr` | Статус только по FR (Marseille). |
| `/status uae` | Статус только по UAE (Dubai). |
| `/restart <country\|all>` | Перезапустить systemd-сервис ретрая для страны (или для всех), сохраняя расчётный интервал и safe-minimum. |
| `/reset <country\|all>` | Без перезапуска очистить расчётный интервал и safe-minimum до дефолтных 60 секунд. |

Каждый блок статуса показывает: исход (успех/ошибка/в процессе), сколько дней воркер уже выполняется, число запросов, успехов, ошибок, текущий адаптивный интервал опроса (и измеренный безопасный минимум, если уже найден), свежие количества активных ВМ и A1 в соответствующем тенанте, разбивку неуспешных попыток по типу кода ошибки Oracle, время последнего обновления (МСК) и текст последнего ответа Oracle.

До настройки allowlist доступен только `/id`.

### Ежедневная сводка

В 9:00 (Europe/Istanbul) бот сам присылает каждому chat ID из `TELEGRAM_ALLOWED_CHAT_IDS` полную сводку `/status all`. Страны, которые ещё не развёрнуты, в сводку просто не попадают — бот не падает и не шлёт ошибок.

## Проверка

### Диагностика неоднозначных ошибок OCI

Каждая попытка получает локальный UUID; `opc-request-id` берётся из ответа
OCI (SDK не поддерживает передачу этого заголовка в LaunchInstance). При `LimitExceeded`
воркер сохраняет снимок в `runtime/<country>/diagnostics/*.json`.
При других необычных ошибках, включая общий `InternalError` без
`Out of host capacity`, снимок снимается не чаще раза в час.
Обычные ошибки capacity и rate limit не запускают дополнительный сбор.

Снимок содержит фактические параметры запуска без metadata/SSH-ключей,
код ошибки и идентификаторы запроса, квоты CPU/RAM AD и региона, список ВМ
в доступных compartments, характеристики исходного диска, совместимость
образа с shape и объём регионального хранилища. Время каждого чтения
записывается отдельно: это последовательные наблюдения, не атомарный
снимок состояния и не доказательство выделения capacity.

Сбор использует только чтение API, без SDK-ретраев: бюджет 90 секунд и
100 запросов, таймауты соединения/чтения 3/8 секунд. Последнее чтение
может завершиться после истечения бюджета. Ошибки доступа или неполный
обход отмечаются `complete=false`; отсутствие данных не считается нулём.
Дополнительные чтения не увеличивают счётчик попыток создания ВМ и не
меняют расчётный интервал. Сохраняются последние 100 снимков на страну.

Файлы имеют права 600, каталог 700 и исключены из Git. Они содержат OCID
ресурсов, но не API-ключи, подписи, токены или SSH metadata; не публикуйте
их без проверки. Ошибка диагностики не останавливает основной воркер.
Идентификатор запроса и UTC-время можно использовать для поиска события
в OCI Audit и обращения в Oracle.

Исходные boot volumes UK/IT/FR/UAE переведены 2026-10-06 на Balanced
10 VPU/ГБ с отключённым auto-tune. После успешного запуска производительность
можно увеличить вручную; воркер не изменяет её автоматически.

```bash
systemctl status oracle-instance-retry@uk.service oracle-instance-retry@it.service oracle-instance-telegram.service
journalctl -u oracle-instance-retry@uk.service -f
journalctl -u oracle-instance-telegram.service -f
cat /opt/oracle-instance-retry/runtime/uk/retry-status.json
cat /opt/oracle-instance-retry/runtime/it/retry-status.json
```

После успеха в `runtime/<country>/` появится `INSTANCE_CREATED`, а соответствующий `retry@<country>.service` завершится штатно (остальные страны продолжат работать независимо).

## Тиражирование на другой сервер

1. Клонируйте репозиторий на новый сервер и один раз выполните раздел «Первый запуск на сервере» (source + бот).
2. На локальном ПК подготовьте секреты новой страны (HAR + ключи) и запустите `prepare_deployment.py --country <code>`.
3. Скопируйте `.deploy-<code>/` на сервер, разложите по `runtime/<code>/`, включите `oracle-instance-retry@<code>.service`.
4. Добавьте свой chat ID в `telegram.env` на новом сервере, если нужен отдельный бот, либо используйте общий бот, если сервер один.

## Структура репозитория

```text
main.py                              OCI retry worker (без изменений на страну)
retry_status.py                      счётчики, последнее сообщение, дата первого запроса
telegram_status_bot.py               мультистрановой Telegram bot
prepare_deployment.py                сборка .deploy-<country> из HAR и ключей
oracle-instance-retry@.service       systemd template: один юнит на страну
oracle-instance-telegram.service     systemd unit для Telegram-бота
```







