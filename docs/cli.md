# Команды Hermes Compute

Используйте Python 3.14 и Linux для контроллера. Из корня репозитория запустите `python3 -IB scripts/hermes-compute.py --help`. Скрипт не требует установки пакета. В примерах ниже `hermes-compute` означает команду из [отдельного окружения](../README.md#установка-команды-hermes-compute). Замените её на `.venv/bin/hermes-compute`, если вы не активировали окружение.

## Сборка и просмотр

| Команда | Что произойдёт |
| --- | --- |
| `hermes-compute bundle PATH` | Создаст новый архив Worker без локальных настроек. |
| `hermes-compute bundle-receiver PATH` | Соберёт отдельный приёмник сеансов. |
| `hermes-compute devices --config FILE` | Прочитает локальный реестр без сетевого опроса. |
| `hermes-compute devices --root DIR` | Вызовет `fleet.py --root DIR list` для каталога контроллера. |
| `hermes-compute projects list --root DIR` | Покажет владельцу только имена из `collaboration.json`, без путей и правил. |
| `hermes-compute worker status --root DIR --sha256 HASH` | Проверит файлы установки по доверенному SHA-256, а не доступность компьютера по сети. |

Не путайте список проектов владельца с доступом отдельного чата. Чат получает свой список через `compute_projects`.

## Команды с изменениями

- `hermes-compute worker install --help` показывает параметры [установщика](installation.md). Запускайте его на компьютере исполнителя. Закрытая регистрация не должна находиться внутри каталога установки.
- `hermes-compute controller start --root DIR` запускает `watch` в текущем терминале. Он может выполнять разрешённые задания. Команда не устанавливает системную службу. Сначала подготовьте [очередь и среду Hermes](queue.md). Поддерживаются `--interval` и `--parallelism`.
- `hermes-compute projects plan --root DIR --store STORE NAME ...` планирует публикацию [снимка проекта](projects.md). `projects publish` требует отдельного `--confirm`. Это не публикация в Git.

## Переход со старой структуры

Старые развёртывания не нужно перемещать автоматически. Новый репозиторий не содержит скриптов в корне. Для прежнего порядка аргументов укажите имя скрипта после `hermes-compute`:

| Прежняя команда из корня | Новый вызов |
| --- | --- |
| `python3 -ISB compute.py --config FILE list` | `hermes-compute compute.py --config FILE list` |
| `python3 -IB dispatch.py --root DIR overview` | `hermes-compute dispatch.py --root DIR overview` |
| `python3 -IB fleet.py --root DIR list` | `hermes-compute fleet.py --root DIR list` |
| `python3 -IB projects.py --help` | `hermes-compute projects.py --help` |
| `python3 -IB install_worker.py --help` | `hermes-compute install_worker.py --help` |

Для `model_probe.py` и `setup_connection.py` действует тот же принцип. Команда принимает только известные имена, а не произвольные файлы.

**Плагин:** укажите абсолютный путь к `src/hermes_compute/controller/dispatch.py` в параметре `controller`. Не указывайте путь к консольной команде. Держите пакет целиком: плагин также вызывает `fleet.py`, `compute_jobs.py` и `model_task.py` из того же каталога. Одного файла `dispatch.py` недостаточно. Плагин по-прежнему поддерживает прежний отдельный комплект скриптов.

См. [начало работы](getting-started.md) и [ограничения среды](architecture.md#что-зависит-от-среды).
