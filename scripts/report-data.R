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
  append_facts(con, stations, sort(unique(c(seq(start, anchor, by = "10 min"), anchor))), anchor)
}

append_facts <- function(con, stations, times, anchor) {
  hours <- (as.numeric(times) %% 86400) / 3600
  day <- floor(as.numeric(times) / 86400)
  peaks <- c(metro = 19, campus = 7, park = 14)
  for (i in seq_len(nrow(stations))) {
    id <- stations$station_id[i]
    cap <- stations$capacity[i]
    phase <- hours - peaks[[id]]
    load <- 0.5 + 0.48 * cos(2 * pi * phase / 24) + 0.08 * sin(2 * pi * day / 7) +
      0.10 * sin(2 * pi * phase * 3)
    # Утренний выезд от метро демонстрирует переход с полной станции ниже порога 15%.
    if (id == "metro") {
      load[hours >= 8 & hours < 8 + 1 / 6] <- 1
      load[hours >= 8 + 1 / 6 & hours < 8 + 1 / 3] <- 0.1
    }
    bikes <- as.integer(pmax(0, pmin(cap, round(cap * load))))
    facts <- data.frame(
      system_id = demo_id, station_id = id, reported_at = times, fetched_at = times,
      observed_until = c(times[-1L], anchor),
      bikes_available = bikes, ebikes_available = as.integer(bikes %/% 3),
      docks_available = cap - bikes, is_installed = TRUE, is_renting = TRUE, is_returning = TRUE
    )
    DBI::dbAppendTable(con, DBI::Id(schema = "core", table = "station_status"), facts)
    DBI::dbExecute(con, paste(
      "insert into core.station_current (system_id, station_id, fetched_at, checked_at,",
      "reported_at, bikes_available, ebikes_available, docks_available,",
      "is_installed, is_renting, is_returning)",
      "values ($1,$2,$3,$3,$3,$4,$5,$6,true,true,true)",
      "on conflict (system_id,station_id) do update set fetched_at=excluded.fetched_at,",
      "checked_at=excluded.checked_at, reported_at=excluded.reported_at,",
      "bikes_available=excluded.bikes_available, ebikes_available=excluded.ebikes_available,",
      "docks_available=excluded.docks_available"
    ), params = list(demo_id, id, anchor, tail(bikes, 1L), tail(bikes, 1L) %/% 3L,
                     cap - tail(bikes, 1L)))
    previous <- if ("bikes_available" %in% names(stations)) {
      stations$bikes_available[i]
    } else {
      bikes[1L]
    }
    delta <- diff(c(previous, bikes))
    changed <- delta != 0L
    if (any(changed)) {
      events <- data.frame(
        system_id = demo_id, station_id = id, occurred_at = times[changed],
        event_type = ifelse(delta[changed] > 0L, "bikes_added", "bikes_removed"),
        details = sprintf('{"count":%d}', abs(delta[changed]))
      )
      DBI::dbAppendTable(con, DBI::Id(schema = "core", table = "station_event"), events)
    }
  }
}

notify_snapshot <- function(con) {
  DBI::dbGetQuery(con, "select pg_notify('snapshot_ready', $1)",
                  params = list(as.character(jsonlite::toJSON(list(system_id = demo_id),
                                                              auto_unbox = TRUE))))
}

refresh_demo <- function(con, anchor) {
  stations <- DBI::dbGetQuery(con, paste(
    "select s.station_id, s.capacity, c.fetched_at, c.checked_at, c.bikes_available",
    "from core.station s join core.station_current c using (system_id, station_id)",
    "join core.system sys on sys.id = s.system_id",
    "where s.system_id = $1 and sys.operator = $2 and s.valid_to is null",
    "and not exists (select 1 from app.system_setting where system_id = $1)"
  ), params = list(demo_id, demo_marker))
  if (!nrow(stations)) return(invisible(NULL))
  if (as.Date(min(stations$checked_at), tz = "UTC") < as.Date(anchor, tz = "UTC")) {
    DBI::dbGetQuery(con, "select pg_advisory_xact_lock(74019036)")
    DBI::dbGetQuery(con, "select core.ensure_station_status_partitions(2)")
  }
  for (i in seq_len(nrow(stations))) {
    station <- stations[i, , drop = FALSE]
    start <- max(station$checked_at, anchor - 63 * 86400)
    if (start >= anchor) next
    next_bucket <- utc_time((floor(as.numeric(start) / 600) + 1) * 600)
    times <- anchor
    if (next_bucket < anchor) times <- c(seq(next_bucket, anchor, by = "10 min"), anchor)
    if (start == station$checked_at) {
      DBI::dbExecute(con, paste(
        "update core.station_status set observed_until = $4",
        "where system_id = $1 and station_id = $2 and fetched_at = $3"
      ), params = list(demo_id, station$station_id, station$fetched_at, times[1L]))
    }
    append_facts(con, station, unique(times), anchor)
  }
  # Пересчитать пропущенный интервал, если аналитика уже обработала его без снимков.
  DBI::dbExecute(con, paste(
    "update mart.rollup_cursor set processed_until = $2",
    "where system_id = $1 and processed_until > $2"
  ), params = list(demo_id, max(min(stations$checked_at), anchor - 63 * 86400)))
  notify_snapshot(con)
}

run_live <- function(con) {
  interval <- max(1, min(60, floor(as.numeric(Sys.getenv("STALE_AFTER_S", "300")) / 2)))
  repeat {
    DBI::dbWithTransaction(con, {
      locked <- DBI::dbGetQuery(
        con, "select pg_try_advisory_xact_lock(hashtextextended($1, 2)) as ok",
        params = list(demo_id)
      )$ok
      if (locked) refresh_demo(con, utc_time(floor(as.numeric(Sys.time()))))
    })
    Sys.sleep(interval)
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
    now <- utc_time(floor(as.numeric(Sys.time())))
    if (is.na(saved)) {
      DBI::dbGetQuery(con, "select pg_advisory_xact_lock(74019036)")
      DBI::dbGetQuery(con, "select core.ensure_station_status_partitions(2)")
      seed_facts(con, now)
    } else {
      refresh_demo(con, now)
    }
    now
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
      sprintf("/demo?station_id=metro&start=%s&end=%s&compare=true\n", start, end), sep = "")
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
  if (length(args) != 1L || !args[1L] %in% c("add", "remove", "live")) {
    stop("Команды: add | remove | live")
  }
  con <- DBI::dbConnect(
    RPostgres::Postgres(), host = Sys.getenv("PGHOST"), port = as.integer(Sys.getenv("PGPORT")),
    dbname = Sys.getenv("PGDATABASE"), user = Sys.getenv("PGUSER"),
    password = Sys.getenv("PGPASSWORD"), timezone = "UTC"
  )
  on.exit(DBI::dbDisconnect(con))
  if (args[1L] == "live") return(run_live(con))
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
  notify_snapshot(con)
  invisible(NULL)
}

main()
