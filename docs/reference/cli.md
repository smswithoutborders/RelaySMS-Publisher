# Command-line tools

| Tool | Runs | Documented in |
| --- | --- | --- |
| `install.sh` | Installs or updates a server install | [Install on a server](../installation/server.md) |
| `manage.sh` | Controls, updates and checks the services | [Services](../operating/services.md#managesh) |
| `publisher.sh` | The admin CLI, as the service user | [Below](#publishersh) |
| `sync-env.sh` | Adds to `.env` the settings `template.env` has and it lacks | [Upgrading](../operating/upgrading.md) |
| `scripts/setup-postgres.sh`, `scripts/setup-mysql.sh` | Sets up a database server | [Database](../installation/database.md) |
| `scripts/setup-rabbitmq.sh` | Sets up a RabbitMQ broker | [Celery broker](../installation/celery-broker.md) |
| `scripts/setup-observability.sh` | Sets up SigNoz and Uptime Kuma | [Observability](../operating/observability.md) |

Run them with `sudo`, and all but `install.sh` from the install directory. Each takes `--help`.

## manage.sh

See [Services](../operating/services.md#managesh).

## publisher.sh

Runs `python3 -m publisher` as the service user. `sudo ./publisher.sh <GROUP> <COMMAND> --help` describes each command.

| Group | Commands | Documented in |
| --- | --- | --- |
| `creds` | `create`, `list`, `scopes`, `set-scopes`, `reset-password`, `disable`, `enable`, `revoke-sessions`, `delete` | [Credentials and access](../operating/credentials.md) |
| `platforms` | `add`, `update`, `list`, `disable`, `enable`, `remove`, `config show`, `config set`, `setup`, `exec` | [Managing adapters](../platforms/manage.md) |
| `gateway-clients` | `suggest`, `create`, `list`, `update`, `disable`, `enable`, `delete`, `countries`, `operators`, `mcc-mnc list` | [Managing gateway clients](../gateway-clients/manage.md) |
| `config` | `check` | [Settings reference](../configuration/settings.md) |
| `seed` | `stats`, `tokens`, `creds`, `platforms`, `gateway-clients` | [Below](#seed) |

It also takes `env` and `shell` ([Services](../operating/services.md#publishersh)).

## seed

Fills a development database with sample data. Run it from a development checkout, not on a server. Each command adds rows and leaves existing ones alone.

Publication stats over the last `--days` days:

```bash
python -m publisher seed stats --count 1000 --days 90
```

Token stats over the last `--days` days, and a stored token for each `linked` event, most of them used at least once:

```bash
python -m publisher seed tokens --count 500 --days 90
```

Credentials with random scopes. The passwords are printed only once:

```bash
python -m publisher seed creds --count 5
```

Sample adapters, such as Gmail and Telegram, registered without their files:

```bash
python -m publisher seed platforms
```

Gateway clients with random numbers:

```bash
python -m publisher seed gateway-clients --count 10
```
