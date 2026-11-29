#!/usr/bin/env Rscript
# Из корня проекта: docker compose exec -T analytics Rscript - add < scripts/report-data.R
source("database.R")

demo_id <- "__gbfs_dashboard_report_demo__"
demo_marker <- "gbfs-dashboard/report-data/v1"

seed_facts <- function(con, anchor) {
  start <- local_midnight(anchor, "UTC") - 63 * 86400
  stations <- data.frame(
    station_id = c("metro", "campus", "park"),
    name = c("Метро", "Кампус", "Парк"),
    region_id = c("centre", "centre", "west"),
    capacity = c(24L, 30L, 18L), lat = c(55.75, 55.76, 55.74), lon = c(37.61, 37.63, 37.59),
    valid_from = start, system_id = demo_id
  )
  DBI::dbAppendTable(con, DBI::Id(schema = "core", table = "region"), data.frame(
    system_id = demo_id, id = c("centre", "west"), name = c("Центр", "Запад")
  ))
  DBI::dbAppendTable(con, DBI::Id(schema = "core", table = "station"), stations)
  times <- seq(start, anchor, by = "hour")
  hours <- as.integer(format(times, "%H", tz = "UTC"))
  day <- as.integer(as.Date(times, tz = "UTC") - as.Date(start, tz = "UTC"))
  for (i in seq_len(nrow(stations))) {
    cap <- stations$capacity[i]
    # Противоположные утренние пики у метро и кампуса, дневной пик в парке.
    peak <- c(19, 7, 14)[i]
    load <- 0.5 + 0.53 * cos(2 * pi * (hours - peak) / 24) + 0.08 * sin(2 * pi * day / 7)
    bikes <- as.integer(pmax(0, pmin(cap, round(cap * load))))
    facts <- data.frame(
      system_id = demo_id, station_id = stations$station_id[i],
      reported_at = times, fetched_at = times, observed_until = pmin(times + 3600, anchor),
      bikes_available = bikes, ebikes_available = as.integer(bikes %/% 3),
      docks_available = cap - bikes, is_installed = TRUE, is_renting = TRUE, is_returning = TRUE
    )
    DBI::dbAppendTable(con, DBI::Id(schema = "core", table = "station_status"), facts)
    current <- tail(facts, 1L)
    current$observed_until <- NULL
    current$reported_at <- anchor
    current$checked_at <- anchor
    DBI::dbAppendTable(con, DBI::Id(schema = "core", table = "station_current"), current)

    delta <- c(0L, diff(bikes))
    changed <- delta != 0L
    events <- data.frame(
      system_id = demo_id, station_id = stations$station_id[i], occurred_at = times[changed],
      event_type = ifelse(delta[changed] > 0L, "bikes_added", "bikes_removed"),
      details = sprintf('{"count":%d}', abs(delta[changed]))
    )
    DBI::dbAppendTable(con, DBI::Id(schema = "core", table = "station_event"), events)
  }
}

add_data <- function(con, system_exists) {
  anchor <- DBI::dbWithTransaction(con, {
    if (!system_exists) {
      DBI::dbExecute(con, paste(
        "insert into core.system (id, name, operator, timezone, gbfs_version)",
        "values ($1, 'Демо — отчёты', $2, 'UTC', '3.0')"
      ), params = list(demo_id, demo_marker))
    }
    saved <- DBI::dbGetQuery(con, paste(
      "select max(checked_at) as anchor from core.station_current where system_id = $1"
    ), params = list(demo_id))$anchor[1L]
    if (is.na(saved)) {
      saved <- utc_time(floor(as.numeric(Sys.time())))
      DBI::dbGetQuery(con, "select pg_advisory_xact_lock(74019036)")
      DBI::dbGetQuery(con, "select core.ensure_station_status_partitions(2)")
      seed_facts(con, saved)
    }
    saved
  })
  cursor <- DBI::dbGetQuery(con, paste(
    "select processed_until from mart.rollup_cursor where system_id = $1"
  ), params = list(demo_id))$processed_until
  stale <- as.numeric(Sys.getenv("STALE_AFTER_S", "300"))
  if (!length(cursor) || cursor < anchor) {
    cat("Снимки готовы. Рассчитываются агрегаты за 63 дня, это займёт несколько минут.\n")
  }
  while (!length(cursor) || cursor < anchor) {
    cursor <- process_chunk(con, demo_id, "UTC", anchor, stale)
  }
  run_insights(con, demo_id, "UTC", anchor, stale)
  end <- format(anchor, "%Y-%m-%dT%H:%M:%SZ", tz = "UTC")
  start <- format(anchor - 30 * 86400, "%Y-%m-%dT%H:%M:%SZ", tz = "UTC")
  cat("Готово. Месячный отчёт по станции Метро:\n",
      sprintf("/ui/manager?system_id=%s&station_id=metro&start=%s&end=%s&compare=true\n",
              demo_id, start, end), sep = "")
}

remove_data <- function(con) {
  retained <- DBI::dbWithTransaction(con, {
    # Порядок синхронизирован с R-воркером. Пользовательские назначения и сеансы сохраняются.
    for (table in c("mart.load_forecast", "mart.station_insight", "mart.rollup_cursor",
                    "mart.station_rollup", "core.station_event", "core.station_status",
                    "core.station_current", "core.station", "core.region")) {
      DBI::dbExecute(con, paste("delete from", table, "where system_id = $1"),
                     params = list(demo_id))
    }
    DBI::dbGetQuery(con, "select id from core.system where id = $1 for update",
                    params = list(demo_id))
    DBI::dbExecute(con, paste(
      "delete from app.zone z where system_id = $1 and name = 'Вся система'",
      "and not exists (select 1 from app.user_scope s where s.zone_id = z.id)"
    ), params = list(demo_id))
    DBI::dbExecute(con, paste(
      "delete from core.system where id = $1",
      "and not exists (select 1 from app.zone where system_id = $1)",
      "and not exists (select 1 from app.auth_session where system_id = $1)"
    ), params = list(demo_id)) == 0L
  })
  cat("Тестовые наблюдения и результаты расчётов удалены.\n")
  if (retained) cat("Карточка системы сохранена для связанных зон или сеансов.\n")
}

main <- function() {
  args <- commandArgs(trailingOnly = TRUE)
  if (length(args) != 1L || !args[1L] %in% c("add", "remove")) stop("Команды: add | remove")
  con <- DBI::dbConnect(
    RPostgres::Postgres(), host = Sys.getenv("PGHOST"), port = as.integer(Sys.getenv("PGPORT")),
    dbname = Sys.getenv("PGDATABASE"), user = Sys.getenv("PGUSER"),
    password = Sys.getenv("PGPASSWORD"), timezone = "UTC"
  )
  on.exit(DBI::dbDisconnect(con))
  # Сеансовые блокировки остаются между транзакциями backfill и снимаются при выходе.
  for (key in c(2L, 4L)) {
    DBI::dbGetQuery(con, "select pg_advisory_lock(hashtextextended($1, $2))",
                    params = list(demo_id, key))
  }
  system <- DBI::dbGetQuery(con, "select operator from core.system where id = $1",
                            params = list(demo_id))
  live <- DBI::dbGetQuery(con, "select 1 from app.system_setting where system_id = $1",
                          params = list(demo_id))
  if (nrow(live) || (nrow(system) && !identical(system$operator[1L], demo_marker))) {
    stop("Идентификатор занят другой системой. Изменения отменены.")
  }
  if (args[1L] == "add") {
    add_data(con, nrow(system) > 0L)
  } else if (nrow(system)) {
    remove_data(con)
  } else {
    cat("Тестовая система отсутствует.\n")
  }
  DBI::dbGetQuery(con, "select pg_notify('snapshot_ready', $1)",
                  params = list(as.character(jsonlite::toJSON(list(system_id = demo_id),
                                                              auto_unbox = TRUE))))
  invisible(NULL)
}

main()
