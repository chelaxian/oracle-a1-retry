# OCI A1 Boot Volume Retry

Переносимый сервис для восстановления OCI Ampere A1 из boot volume, когда Console возвращает `Out of capacity`. Он выполняет API-ретраи, записывает статистику и отдаёт её через Telegram-команду `/status`.

Сервис не обходит квоты: для Always Free настройка рассчитана на суммарные `2 OCPU / 12 GB`.

## Возможности

- запуск `VM.Standard.A1.Flex` из конкретного boot volume;
- получение AD, compartment, subnet и настроек VNIC из очищенного HAR;
- повтор каждые 60 секунд только при временных ошибках capacity;
- остановка при ошибках прав или конфигурации;
- `retry-status.json`: запросы, успехи, ошибки, последний ответ;
- Telegram-бот с защищённой командой `/status`.

## Безопасность

Никогда не коммитьте приватный OCI key, Telegram token, HAR с cookie/Authorization, `oci_config`, `oci.env` или `runtime`. Они исключены через `.gitignore`.

Нужен именно **API signing key**, а не OCI auth token и не personal access token.

## Подготовка секретов на локальном ПК

Создайте папку `secrets` вне репозитория:

| Файл | Содержимое |
| --- | --- |
| `cloud.oracle.com.har` | Очищенный HAR запроса `POST /20160918/instances`. |
| `oci_config_preview.txt` | **Configuration file preview** из Oracle Console: `[DEFAULT]`, `user`, `fingerprint`, `tenancy`, `region`, `key_file`. |
| `oci_api_private_key.pem` | Приватный OCI API signing key. |
| `instance_ssh_key.pub` | Public SSH key для новой ВМ. |
| `telegram_bot_token` | Необязательный token BotFather, одна строка. |

Путь создания OCI key: **Profile icon → User settings → Resources → API keys → Add API key → Generate API key pair → Download private key → Add**.

Соберите закрытую папку `.deploy`:

```powershell
python .\prepare_deployment.py `
  --har C:\path\to\secrets\cloud.oracle.com.har `
  --config-preview C:\path\to\secrets\oci_config_preview.txt `
  --private-key C:\path\to\secrets\oci_api_private_key.pem `
  --ssh-public-key C:\path\to\secrets\instance_ssh_key.pub `
  --telegram-token C:\path\to\secrets\telegram_bot_token
```

В `.deploy/` появятся `oci_config`, `oci_api_private_key.pem`, `instance_ssh_key.pub`, `oci.env` и `telegram_bot_token`. Не передавайте эту папку через Git.

## Развёртывание на Ubuntu

Нужны root-доступ по SSH, Python 3.10+ и Git.

```bash
git clone https://github.com/YOUR_ACCOUNT/oracle-a1-retry.git
cd oracle-a1-retry
sudo install -d -m 700 /opt/oracle-instance-retry/runtime
sudo install -d -m 755 /opt/oracle-instance-retry/source
sudo cp main.py retry_status.py telegram_status_bot.py requirements.txt /opt/oracle-instance-retry/source/
sudo cp .deploy/oci_config .deploy/oci_api_private_key.pem .deploy/instance_ssh_key.pub .deploy/oci.env /opt/oracle-instance-retry/runtime/
sudo cp .deploy/telegram_bot_token /opt/oracle-instance-retry/runtime/  # если нужен Telegram
sudo chmod 600 /opt/oracle-instance-retry/runtime/oci_config /opt/oracle-instance-retry/runtime/oci_api_private_key.pem /opt/oracle-instance-retry/runtime/oci.env /opt/oracle-instance-retry/runtime/telegram_bot_token
sudo python3 -m venv /opt/oracle-instance-retry/source/.venv
sudo /opt/oracle-instance-retry/source/.venv/bin/pip install -r /opt/oracle-instance-retry/source/requirements.txt
sudo cp oracle-instance-retry.service oracle-instance-telegram.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now oracle-instance-retry.service oracle-instance-telegram.service
```

Если Telegram не нужен, не копируйте token и не включайте `oracle-instance-telegram.service`.

## Telegram `/status`

После запуска отправьте боту `/id` и получите свой числовой `chat ID`. На сервере добавьте его в `/opt/oracle-instance-retry/runtime/oci.env`:

```text
TELEGRAM_ALLOWED_CHAT_IDS=123456789
```

Для нескольких пользователей используйте ID через запятую и перезапустите бота:

```bash
sudo systemctl restart oracle-instance-telegram.service
```

`/status` показывает число запросов, успешных и неуспешных попыток, последний результат и последнее сообщение. До настройки allowlist доступен только `/id`.

## Проверка

```bash
systemctl status oracle-instance-retry.service oracle-instance-telegram.service
journalctl -u oracle-instance-retry.service -f
journalctl -u oracle-instance-telegram.service -f
cat /opt/oracle-instance-retry/runtime/retry-status.json
```

После успеха появится `/opt/oracle-instance-retry/runtime/INSTANCE_CREATED`, а retry-service завершится штатно.

## Структура

```text
main.py                           OCI retry worker
retry_status.py                   счётчики и последнее сообщение
telegram_status_bot.py            Telegram long-polling bot
prepare_deployment.py             создание закрытой .deploy из HAR и ключей
oracle-instance-retry.service     systemd retry worker
oracle-instance-telegram.service  systemd Telegram bot
```
