# Диагностика и восстановление

## Расположение компонентов

| Компонент | test | staging |
|---|---|---|
| Узел Debian | auction-test, 10.0.2.6 | auction-staging, 10.0.2.7 |
| SSH с Windows | 127.0.0.1:301 | 127.0.0.1:302 |
| Приложение на узле | 127.0.0.1:18000 | 127.0.0.1:18000 |
| Каталог доставки | /opt/auction-test | /opt/auction-staging |
| Метрики | /opt/auction-agent, Prometheus Agent | /opt/auction-monitoring, Prometheus и Grafana |

Локальные SSH-туннели: приложение test — `http://127.0.0.1:18001`, staging —
`http://127.0.0.1:18002`, Grafana — `http://127.0.0.1:13000`, Prometheus —
`http://127.0.0.1:19090`. Grafana: папка Auction, панель
«Аукционы: приложение и инфраструктура», UID `auction-service`.
Пароли находятся вне Git, в закрытом каталоге контроллера
`~/.config/auction-lab`. Административный вход выполняется SSH-ключом.

Приложение отдаёт `/health`, `/ready`, `/version`, `/metrics`.
`/health` проверяет HTTP-процесс; `/ready` открывает SQLite и проверяет схему.
`/metrics` остаётся доступен при ошибке БД и сообщает её категорию.
Запросы к `/metrics` не увеличивают счётчик пользовательских запросов.

## Поиск причины

1. Определить окружение и время начала по панели или Prometheus Alerts.
   `AuctionUnavailable` означает ошибку сбора HTTP; `AuctionDatabaseUnavailable` —
   недоступную БД; `AuctionTelemetryStale` и `AuctionTelemetryMissing` — потерю
   данных агента. Оповещение БД переходит в firing после 30 секунд ошибки.
2. На нужном узле прочитать только идентификатор текущего контейнера:

   ```sh
   root=/opt/auction-test  # для staging: /opt/auction-staging
   container=$(sudo -n jq -r '.current.container' "$root/state.json")
   sudo -n docker inspect --format '{{json .State}}' "$container"
   curl -i http://127.0.0.1:18000/ready
   curl -fsS http://127.0.0.1:18000/metrics | grep '^auction_database_'
   sudo -n docker logs --since 5m "$container" 2>&1 | jq -R 'fromjson? | select(.level == "ERROR")'
   ```

   JSON-событие содержит timestamp, level, event, method, route, status, result,
   duration_ms, request_id, component и failure_reason. Идентификатор совпадает
   с заголовком `X-Request-ID`. Route содержит шаблон, например
   `/api/v1/auctions/{auction_id}`; неизвестные адреса записываются как unmatched.
   Тела, query string, Cookie, Authorization, пароли и исходные тексты исключений
   в журнал не передаются. Не копировать в issue полные env, cookie и секреты.
3. Сопоставить component=database и failure_reason с
   `auction_database_problem{reason="..."}`. Категории: missing_file, permissions,
   schema_or_sqlite, filesystem. При ошибке БД показатели проданных лотов и
   открытых аукционов отсутствуют: нулевые значения не подставляются.
4. Проверить права БД и ресурсы, не изменяя данные:

   ```sh
   sudo -n docker exec --user 0 "$container" stat -c '%u:%g %a %s' /data/auctions.db
   df -h /
   free -h
   sudo -n docker stats --no-stream "$container"
   ```

   Для плохой схемы использовать проверенные миграции и резервную копию.
   При нехватке диска сначала определить источник роста; не удалять Docker
   volumes или SQLite для освобождения места.

## Восстановление

- Ошибка прав: восстановить ранее зафиксированные owner/group/mode БД.
  Приложение работает как UID/GID 10001, поэтому файл и каталог должны быть
  доступны этому пользователю. Не назначать 777. После исправления повторить
  `/ready` и проверить `auction_database_ready == 1`; перезапуск не требуется.
  Штатное исправление после инцидента: `ansible-playbook site.yml --limit test`
  из infra контроллера. Роль находит существующий именованный volume принятого
  контейнера и устанавливает UID/GID 10001, mode 0600 до запуска приложения.
  Отсутствующий файл или symlink блокирует применение, пустая БД не создаётся.
- Потеря телеметрии test: проверить готовность агента на 127.0.0.1:9091,
  его журнал и соединение с 10.0.2.7:9090. Вход на 9090 разрешён firewall
  только test и loopback. Не открывать приёмник всем адресам.
- Плохая конфигурация: исправить источник в `infra/`, выполнить `make infra-check`
  и применить playbook. Роль сначала запускает promtool и Compose validation,
  затем активирует файлы и вызывает handler.
- Плохой релиз: использовать штатный `scripts/deploy.py rollback --root ...`
  от deployment-пользователя; не менять тег образа и `state.json` вручную.
  Инструмент останавливает приложение, восстанавливает согласованную копию БД,
  запускает предыдущий образ и повторяет HTTP-приёмку.

Завершение инцидента: `/ready` 200, БД ready=1, обе серии `up` свежие,
оповещение resolved, предметные показатели снова присутствуют, продажи
сохранились. Зафиксировать время, признаки, подтверждённую причину, действие
и проверку восстановления. После этого отдельным изменением добавить барьер,
который обнаруживает такую причину до следующего развёртывания.

## Барьеры выпуска

Автоматические: Ruff, Bandit, тесты и покрытие, мутации, миграции, резервное
копирование, аудит зависимостей, Gitleaks, Trivy, запуск контейнера, репетиция
доставки, две временные Debian-ВМ, проверка метрик и идемпотентности.
Приёмка релиза 0.4.0 проверяет настоящую продажу, комиссию, закрытие аукциона,
список CLOSED и данные `/metrics`. Ошибка возвращает предыдущий релиз.

Организационные: issue, отдельная ветка, описание критического diff,
независимое согласование владельца кода на актуальный SHA, обязательные
ci-gate и critical-review, защищённый main, публикация проверенного образа
только из main, секреты staging только для защищённых веток.

## Источники конфигурации

- `app/observability.py`, `app/logging.json` — JSON-события и метрики.
- `infra/roles/monitoring/` — Compose, Prometheus, правила и панели Grafana.
- `infra/roles/baseline/templates/auction-firewall.j2` — сетевые ограничения.
- `infra/tests/rehearsal.py` — сбор метрик из двух временных Debian-ВМ в CI.
- `scripts/release_check.py` — HTTP-приёмка и совместимость с откатом на 0.3.x.

Prometheus Agent и remote write настроены по
[документации Prometheus](https://prometheus.io/docs/prometheus/latest/prometheus_agent/).
Панели и источник данных восстанавливаются через
[Grafana provisioning](https://grafana.com/docs/grafana/latest/administration/provisioning/).

## Проверенный инцидент и улучшение процесса

3 декабря 2026 года после принятого выпуска 0.4.0/7ea0014 на test временно
установлен mode 000 у SQLite. Процесс продолжал отвечать на /health, /ready
возвращал 503, /metrics оставался доступен и сообщал database_ready=0 и
reason=permissions. JSON-событие component=database содержало request_id
из заголовка ошибочного ответа. AuctionDatabaseUnavailable перешёл в firing
через 55 секунд после начала. Исходный mode 0644 восстановлен, alert снят,
все 3 продажи сохранены, контейнер не перезапускался. Staging оставался готов.

После инцидента добавлены два барьера. `make container-check` в отдельном
контейнере от UID 10001 проверяет отказ прав, HTTP 503, метрику причины и
восстановление HTTP 200. Роль application управляет mode 0600 и владельцем
существующего SQLite. Инфраструктурная репетиция намеренно меняет права test,
проверяет исправление только этого узла без замены релиза и перезапуска,
затем требует повтор changed=0. Policy-check обнаруживает удаление вызова
контейнерного сценария из приёмки.
Доставка также устанавливает mode 0600 в новом volume до запуска HTTP-сервиса.
Репетиция доставки проверяет этот режим у принятого и восстановленного релиза.
