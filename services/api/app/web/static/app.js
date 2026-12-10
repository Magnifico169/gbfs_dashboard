"use strict";
let refreshing;
async function renew() {
  if (!refreshing) {
    const run = async () => {
      const response = await fetch("/ui/refresh", {
        method: "POST",
        credentials: "same-origin",
      });
      if (!response.ok) {
        if ([401, 403].includes(response.status)) location.assign("/login");
        throw new Error("Не удалось обновить сеанс");
      }
      location.reload();
    };
    refreshing = (
      navigator.locks ? navigator.locks.request("gbfs-refresh", run) : run()
    ).finally(() => {
      refreshing = null;
    });
  }
  return refreshing;
}
const instances = new Map();
let mapView;
const chartSettings = {
  metric: null,
  style: "line",
  color: "#087f72",
  comparisonColor: "#6f75a9",
  lineWidth: "2",
  lineType: "solid",
  trend: false,
};
const linePatterns = { solid: [], dashed: [8, 5], dotted: [2, 4] };
let reportDetailsOpen = false;
let chartSettingsOpen = false;
function clean() {
  for (const [element, destroy] of instances)
    if (!element.isConnected) {
      destroy();
      instances.delete(element);
    }
}
function message(text) {
  const element = document.querySelector("#connection");
  element.hidden = !text;
  element.textContent = text;
}
function chart(element, data, series, time = true, percent = false) {
  if (
    !data[0].length ||
    !data.slice(1).some((row) => row.some((v) => v !== null))
  ) {
    element.textContent = "Нет подтверждённых наблюдений для графика.";
    return;
  }
  const zone = element.dataset.timezone || "UTC";
  const date = (value) =>
    value == null
      ? "—"
      : new Date(value * 1000).toLocaleString("ru-RU", { timeZone: zone });
  const width = () => Math.max(180, element.clientWidth);
  const height = () => parseInt(getComputedStyle(element).getPropertyValue("--plot-height"), 10) || 280;
  const plot = new uPlot(
    {
      width: width(),
      height: height(),
      scales: { x: { time }, ...(percent ? { y: { range: [0, 100] } } : {}) },
      series: [
        {
          label: time ? "Время" : "Час",
          value: time ? (_, v) => date(v) : undefined,
        },
        ...series.map((s) => ({
          ...s,
          spanGaps: false,
          value: (_, v) => (v == null ? "—" : v.toFixed(2) + (percent ? "%" : "")),
        })),
      ],
      axes: [
        {
          values: time ? (_, ticks) => ticks.map(date) : undefined,
          space: 140,
          size: 65,
        },
        { values: percent ? (_, ticks) => ticks.map((value) => value + "%") : undefined },
      ],
    },
    data,
    element,
  );
  const observer = new ResizeObserver(() =>
    plot.setSize({ width: width(), height: height() }),
  );
  observer.observe(element);
  instances.set(element, () => {
    observer.disconnect();
    plot.destroy();
  });
}
function drawChart(element) {
  const payload = JSON.parse(
    document.getElementById(element.dataset.chart).textContent,
  );
  const kind = element.dataset.kind;
  if (kind === "station") {
    const [time, bikes] = chartMath.points(payload.items);
    const [, docks] = chartMath.points(payload.items, "docks");
    chart(
      element,
      [time, bikes, docks],
      [
        { label: "Транспорт", stroke: "#087f72" },
        { label: "Свободные места", stroke: "#c18538" },
      ],
    );
    return;
  }
  const report = payload.report;
  if (kind === "electric") {
    const data = report.series.map((row) => ({
      ...row,
      bikes_seconds: row.ebikes_seconds * 100,
      observed_seconds: row.bikes_with_ebikes_seconds,
    }));
    const values = chartMath.points(data);
    chart(element, values, [{ label: "Электрических, %", stroke: "#087f72" }]);
    return;
  }
  if (kind === "demand") {
    if (report.resolution === "day") {
      element.textContent =
        "Для часового спроса выберите интервал короче 42 дней.";
      return;
    }
    const hours = Array(24).fill(null);
    for (const row of report.series) {
      if (!row.observed_seconds) continue;
      const hour = Number(
        new Intl.DateTimeFormat("en-GB", {
          hour: "2-digit",
          hourCycle: "h23",
          timeZone: element.dataset.timezone,
        }).format(new Date(row.bucket_start)),
      );
      hours[hour] = (hours[hour] ?? 0) + row.bikes_removed;
    }
    chart(
      element,
      [Array.from({ length: 24 }, (_, i) => i), hours],
      [{ label: "Выбытия (нижняя оценка)", stroke: "#087f72" }],
      false,
    );
    return;
  }
  if (kind === "report") {
    const { style, color, comparisonColor, lineWidth, lineType, trend } = chartSettings;
    const metric = chartSettings.metric || element.dataset.defaultMetric;
    const metricLabels = { occupancy: "Занятость", bikes: "Транспорт", docks: "Свободные места" };
    let [time, values] = chartMath.points(report.series, metric);
    const previous = payload.previous;
    const shift = previous ? (Date.parse(report.start) - Date.parse(previous.start)) / 1000 : 0;
    if (!time.length && previous) {
      [time] = chartMath.points(previous.series, metric);
      time = time.map((value) => value + shift);
      values = time.map(() => null);
    }
    const data = [time, values];
    const primary = {
      label: metricLabels[metric],
      stroke: color,
    };
    if (style === "bars") {
      primary.paths = uPlot.paths.bars({ size: [0.8, 24] });
      primary.fill = color;
      primary.width = 0;
    } else {
      primary.width = Number(lineWidth);
      primary.dash = linePatterns[lineType];
    }
    const series = [primary];
    if (trend) {
      const bands = chartMath.bollinger(values);
      data.push(bands.mean, bands.lower, bands.upper);
      series.push(
        { label: "Среднее за 20 точек", stroke: "#a86d27" },
        { label: "Нижняя граница", stroke: "#78857e", dash: [5, 4] },
        { label: "Верхняя граница", stroke: "#78857e", dash: [5, 4] },
      );
    }
    if (previous) {
      // Сопоставляем покрывающие корзины на общей относительной шкале.
      data.push(chartMath.alignPrevious(previous.series, time, shift, metric));
      series.push({
        label: "Период сравнения",
        stroke: comparisonColor,
        dash: [6, 3],
      });
    }
    chart(element, data, series, true, metric === "occupancy");
    return;
  }
  if (kind === "profile") {
    const colors = [
      "#087f72",
      "#547f9c",
      "#b98435",
      "#a8615c",
      "#7873a6",
      "#578953",
      "#777777",
    ];
    const labels = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
    const values = Array.from({ length: 7 }, (_, day) =>
      Array.from({ length: 24 }, (_, hour) => {
        const rows = report.profile.filter(
          (p) => p.weekday === day + 1 && p.hour === hour,
        );
        const weight = rows.reduce((sum, r) => sum + r.observed_seconds, 0);
        return weight
          ? (100 *
              rows.reduce(
                (sum, r) => sum + r.occupancy * r.observed_seconds,
                0,
              )) /
              weight
          : null;
      }),
    );
    chart(
      element,
      [Array.from({ length: 24 }, (_, i) => i), ...values],
      labels.map((label, i) => ({ label, stroke: colors[i] })),
      false,
    );
    return;
  }
  if (kind === "forecast") {
    const points = (report.forecast?.points || []).filter(
      (p) => Date.parse(p.time) > Date.parse(report.end),
    );
    chart(
      element,
      [
        points.map((p) => Date.parse(p.time) / 1000),
        ...["value", "lower", "upper"].map((key) =>
          points.map((p) => p[key] * 100),
        ),
      ],
      [
        { label: "Прогноз, %", stroke: "#087f72" },
        { label: "Нижняя, %", stroke: "#a7b3ad" },
        { label: "Верхняя, %", stroke: "#a7b3ad" },
      ],
    );
  }
}
function drawMap(element) {
  const rows = JSON.parse(
    document.getElementById(element.dataset.map).textContent,
  ).filter((row) => Number.isFinite(row.lat) && Number.isFinite(row.lon));
  const key = JSON.stringify([element.dataset.system, element.dataset.search, element.dataset.problems]);
  if (!rows.length) {
    element.classList.add("map-empty");
    element.textContent = "Нет станций для отображения на карте.";
    mapView = null;
    return;
  }
  const map = L.map(element);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution:
      '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
  }).addTo(map);
  const markers = new Map();
  for (const row of rows) {
    const position = JSON.stringify([row.lat, row.lon]);
    if (!markers.has(position)) markers.set(position, []);
    markers.get(position).push(row);
  }
  const bounds = [];
  for (const group of markers.values()) {
    const point = [group[0].lat, group[0].lon];
    bounds.push(point);
    const popup = document.createElement("div");
    popup.className = "station-map-links";
    for (const row of group) {
      const link = document.createElement("a");
      link.textContent = row.name + " · " + (row.issue || "Доступна");
      link.href = "/ui/operator/station?" + new URLSearchParams({
        system_id: element.dataset.system,
        station_id: row.station_id,
      });
      popup.append(link);
    }
    const hasFresh = group.some((row) => row.quality === "fresh");
    const hasIssue = group.some((row) => row.issue);
    L.circleMarker(point, {
      radius: group.length > 1 ? 8 : 5,
      weight: 1,
      fillOpacity: 0.85,
      color: !hasFresh ? "#858d8b" : hasIssue ? "#b77927" : "#087f72",
    })
      .addTo(map)
      .bindPopup(popup);
  }
  if (mapView?.key === key) map.setView(mapView.center, mapView.zoom);
  else map.fitBounds(bounds, { padding: [20, 20], maxZoom: 15 });
  instances.set(element, () => {
    mapView = { key, center: map.getCenter(), zoom: map.getZoom() };
    map.remove();
  });
}
function drawVisualizations() {
  for (const element of document.querySelectorAll(".chart, .station-map")) {
    if (element.dataset.initialized || element.closest("details:not([open])")) continue;
    element.dataset.initialized = "true";
    try {
      element.classList.contains("chart") ? drawChart(element) : drawMap(element);
    } catch {
      element.textContent = "Не удалось отобразить данные.";
    }
  }
}

function updateLineControls() {
  for (const input of document.querySelectorAll("[data-line-control]")) {
    input.disabled = chartSettings.style === "bars";
  }
}

function initialize() {
  clean();
  if (document.querySelector("[data-session-expired]"))
    renew().catch((error) => message(error.message));

  const countries = typeof Intl.DisplayNames === "function"
    ? new Intl.DisplayNames(["ru"], { type: "region" })
    : null;
  for (const element of document.querySelectorAll("[data-system-name][data-country]")) {
    const { systemName, location, country, labelId } = element.dataset;
    const countryName = country && /^[A-Z]{2}$/.test(country) && countries
      ? countries.of(country)
      : country;
    const geography = [location, countryName].filter(Boolean).join(", ");
    element.textContent = [systemName, geography || "География не указана", labelId].filter(Boolean).join(" · ");
  }

  const timezone = document.querySelector("[data-system-timezone]")?.dataset.systemTimezone;
  if (timezone) document.querySelector("[data-footer-timezone]").textContent = timezone;

  const filter = document.querySelector("#report-filter");
  if (filter && !filter.elements.start.hasAttribute("data-initial-value")) {
    for (const name of ["start", "end"]) {
      const input = filter.elements[name];
      input.dataset.initialValue = input.value;
    }
    const details = document.querySelector("[data-report-details]");
    details.open = reportDetailsOpen || details.open;
    document.querySelector(".chart-settings").open = chartSettingsOpen;
    for (const input of document.querySelectorAll("[data-chart-setting]")) {
      const value = chartSettings[input.dataset.chartSetting];
      if (value === null) continue;
      if (input.type === "checkbox") input.checked = value;
      else input.value = value;
    }
    updateLineControls();
  }
  drawVisualizations();

  const system = document.querySelector("[data-stream-system]")?.dataset.streamSystem;
  if (system && system !== streamSystem) connect(system);
}
let live,
  retry,
  polling,
  attempts = 0,
  streamSystem,
  lastUpdate;
function connect(system) {
  live?.close();
  clearTimeout(retry);
  streamSystem = system;
  const source = new EventSource(
    "/ui/stream?" + new URLSearchParams({ system_id: system }),
  );
  live = source;
  const update = () => {
    if (live !== source) return;
    attempts = 0;
    lastUpdate = Date.now();
    message("");
    document.body.dispatchEvent(new Event("refresh-board"));
  };
  live.addEventListener("snapshot", update);
  // HTML берётся из того же ограниченного кэша; частые дельты объединяются.
  live.addEventListener("delta", () => {
    if (!lastUpdate || Date.now() - lastUpdate >= 3000) update();
  });
  live.addEventListener("auth_expired", () => {
    if (live !== source) return;
    source.close();
    renew().catch((e) => message(e.message));
  });
  const reconnect = () => {
    if (live !== source) return;
    source.close();
    clearTimeout(retry);
    message(
      "Нет связи с потоком. Используется опрос каждые 30 секунд; последнее обновление: " +
        (lastUpdate
          ? new Date(lastUpdate).toLocaleTimeString("ru-RU")
          : "ещё не получено"),
    );
    retry = setTimeout(
      () => connect(system),
      Math.min(30000, 1000 * 2 ** Math.min(attempts++, 5)) *
        (0.8 + Math.random() * 0.4),
    );
  };
  live.addEventListener("reset", reconnect);
  live.addEventListener("unavailable", reconnect);
  live.onerror = reconnect;
}
document.addEventListener("DOMContentLoaded", () => {
  initialize();
  if (streamSystem) {
    polling = setInterval(
      () => document.body.dispatchEvent(new Event("refresh-board")),
      30000,
    );
  }
});
let focusedFilter;
document.body.addEventListener("htmx:afterSwap", () => {
  initialize();
  if (focusedFilter) {
    document.querySelector("#report-filter")?.elements[focusedFilter]?.focus({ preventScroll: true });
    focusedFilter = null;
  }
});
document.body.addEventListener("htmx:historyRestore", initialize);
document.body.addEventListener("htmx:beforeSwap", (event) => {
  const report = ["analytics", "operator-dashboard"].includes(event.detail.target?.id);
  if (report && document.activeElement?.form?.id === "report-filter") {
    focusedFilter = document.activeElement.name;
  }
  if (event.detail.xhr.status >= 400) {
    focusedFilter = null;
    event.detail.shouldSwap = false;
    if (event.detail.xhr.status === 401) {
      renew().catch((e) => message(e.message));
      return;
    }
    const error = document.querySelector("#request-error");
    error.hidden = false;
    error.textContent = `Не удалось обновить данные (HTTP ${event.detail.xhr.status}). Последние значения сохранены. request_id: ${event.detail.xhr.getResponseHeader("X-Request-ID") || "не получен"}.`;
    if (report && event.detail.xhr.status === 422) {
      const response = new DOMParser().parseFromString(event.detail.xhr.responseText, "text/html");
      const hint = response.querySelector(".error h1 + p")?.textContent?.trim();
      if (hint) error.textContent = hint;
    }
    if (!report && [403, 404].includes(event.detail.xhr.status)) location.reload();
  } else if (event.detail.xhr.status >= 200) {
    document.querySelector("#request-error").hidden = true;
    if (report) message("");
  }
});
document.body.addEventListener("htmx:sendError", () =>
  message("Сеть недоступна. Показаны последние полученные данные."),
);

const calendarMonthLabel = new Intl.DateTimeFormat("ru-RU", {
  month: "long", year: "numeric", timeZone: "UTC",
});
const calendarDayLabel = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "long", year: "numeric", timeZone: "UTC",
});

function renderCalendar(dialog, monthStart) {
  const month = monthStart.toISOString().slice(0, 7);
  const today = dialog.dataset.today;
  const first = dialog.dataset.rangeStart || dialog.dataset.startDate;
  const last = dialog.dataset.rangeStart || dialog.dataset.endDate;
  dialog.dataset.month = month;
  dialog.querySelector("#calendar-month").textContent = calendarMonthLabel.format(monthStart);
  dialog.querySelector('[data-calendar-step="1"]').disabled = month >= today.slice(0, 7);

  const days = dialog.querySelector(".calendar-days");
  days.replaceChildren();
  const dayOffset = (monthStart.getUTCDay() + 6) % 7;
  for (let index = 0; index < dayOffset; index++) days.append(document.createElement("span"));

  const lastDay = new Date(monthStart);
  lastDay.setUTCMonth(monthStart.getUTCMonth() + 1, 0);
  for (let day = 1; day <= lastDay.getUTCDate(); day++) {
    const date = month + "-" + String(day).padStart(2, "0");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "quiet";
    button.classList.toggle("in-range", date > first && date < last);
    button.textContent = day;
    button.dataset.calendarDate = date;
    button.disabled = date > today;
    button.setAttribute("aria-label", calendarDayLabel.format(new Date(date + "T00:00:00Z")));
    button.setAttribute("aria-pressed", String(date === first || date === last));
    days.append(button);
  }
}

function setCalendarMode(dialog, mode) {
  dialog.dataset.mode = mode;
  delete dialog.dataset.rangeStart;
  for (const button of dialog.querySelectorAll("[data-calendar-mode]")) {
    button.setAttribute("aria-pressed", String(button.dataset.calendarMode === mode));
  }
  dialog.querySelector("#calendar-instruction").textContent =
    mode === "day" ? "Выберите день." : "Выберите начало диапазона.";
  renderCalendar(dialog, new Date(dialog.dataset.month + "-01T00:00:00Z"));
}

function openCalendar(trigger) {
  const fields = trigger.form.elements;
  const dialog = document.querySelector("#report-calendar");
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-GB", {
      timeZone: dialog.dataset.timezone,
      year: "numeric", month: "2-digit", day: "2-digit",
    }).formatToParts(new Date()).map(({ type, value }) => [type, value]),
  );
  const today = parts.year + "-" + parts.month + "-" + parts.day;
  const pendingDays = fields.days.disabled ? [] : fields.days.value.split("/");
  const start = pendingDays[0] || fields.start.value.slice(0, 10) || today;
  const end = fields.end.valueAsNumber;
  const lastDay = pendingDays[1] ||
    (Number.isFinite(end) ? new Date(end - 1).toISOString().slice(0, 10) : start);
  const date = lastDay <= today ? lastDay : today;
  dialog.dataset.today = today;
  dialog.dataset.startDate = start;
  dialog.dataset.endDate = lastDay;
  dialog.dataset.month = date.slice(0, 7);
  setCalendarMode(dialog, "day");
  dialog.showModal();
  dialog.querySelector('[data-calendar-date="' + date + '"]:enabled')?.focus();
}

function selectCalendarDate(dialog, date) {
  if (dialog.dataset.mode === "range" && !dialog.dataset.rangeStart) {
    dialog.dataset.rangeStart = date;
    const label = calendarDayLabel.format(new Date(date + "T00:00:00Z"));
    dialog.querySelector("#calendar-instruction").textContent = "Начало — " + label + " Выберите дату конца.";
    renderCalendar(dialog, new Date(dialog.dataset.month + "-01T00:00:00Z"));
    dialog.querySelector('.calendar-days [aria-pressed="true"]').focus();
    return;
  }

  const days = [dialog.dataset.rangeStart || date, date].sort().join("/");
  const form = document.querySelector("#report-filter");
  const fields = form.elements;
  clearTimeout(reportTimer);
  fields.days.value = days;
  fields.days.disabled = false;
  fields.preset.value = "custom";
  fields.start.disabled = fields.end.disabled = true;
  dialog.close();
  htmx.trigger(form, "refresh-report");
}

let reportTimer;
document.addEventListener("change", (event) => {
  const input = event.target;
  const form = input.form;
  if (form?.id === "report-filter") {
    clearTimeout(reportTimer);
    const fields = form.elements;
    if (["preset", "start", "end"].includes(input.name)) fields.days.disabled = true;
    if (input.name === "preset") {
      fields.start.disabled = fields.end.disabled = input.value !== "custom";
    }
    if (input.name === "system_id") {
      fields.station_id.value = "";
      fields.station_id.disabled = input.value !== form.dataset.system;
    }
    const update = () => {
      if (form.isConnected && form.reportValidity()) htmx.trigger(form, "refresh-report");
    };
    if (input.name === "start" || input.name === "end") reportTimer = setTimeout(update, 250);
    else update();
  } else if (input.matches("[data-chart-setting]")) {
    chartSettings[input.dataset.chartSetting] = input.type === "checkbox" ? input.checked : input.value;
    updateLineControls();
    const chart = document.querySelector('[data-kind="report"]');
    instances.get(chart)?.();
    instances.delete(chart);
    chart.replaceChildren();
    delete chart.dataset.initialized;
    drawVisualizations();
  } else if (form?.matches("[data-auto-submit]")) {
    form.requestSubmit();
  }
});
document.addEventListener("toggle", (event) => {
  const details = event.target;
  if (details.matches("[data-report-details]")) {
    reportDetailsOpen = details.open;
    if (details.open) drawVisualizations();
  }
  if (details.matches(".chart-settings")) chartSettingsOpen = details.open;
}, true);
document.addEventListener("click", (event) => {
  if (event.target.closest("[data-open-stations]")) {
    document.querySelector("[data-report-details]").open = true;
  }
  const calendar = event.target.closest("[data-report-calendar]");
  if (calendar) {
    openCalendar(calendar);
    return;
  }
  if (event.target.matches("#report-calendar[open]")) {
    const { left, right, top, bottom } = event.target.getBoundingClientRect();
    if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) {
      event.target.close();
    }
    return;
  }
  const calendarAction = event.target.closest("[data-calendar-date], [data-calendar-step], [data-calendar-mode]");
  if (calendarAction) {
    const dialog = calendarAction.closest("dialog");
    if (calendarAction.dataset.calendarMode) {
      setCalendarMode(dialog, calendarAction.dataset.calendarMode);
    } else if (calendarAction.dataset.calendarStep) {
      const month = new Date(dialog.dataset.month + "-01T00:00:00Z");
      month.setUTCMonth(month.getUTCMonth() + Number(calendarAction.dataset.calendarStep));
      renderCalendar(dialog, month);
    } else {
      selectCalendarDate(dialog, calendarAction.dataset.calendarDate);
    }
    return;
  }
  if (event.target.closest("[data-reload]")) location.reload();
  if (event.target.closest("[data-print]")) {
    const details = document.querySelector("[data-report-details]");
    const wasOpen = details?.open;
    if (details) details.open = true;
    drawVisualizations();
    window.print();
    if (details) details.open = wasOpen;
  }
  const button = event.target.closest("[data-sort]");
  if (!button) return;
  const cell = button.closest("th"),
    table = button.closest("table"),
    index = cell.cellIndex;
  const direction = cell.getAttribute("aria-sort") === "descending" ? 1 : -1;
  for (const th of table.querySelectorAll("th"))
    th.removeAttribute("aria-sort");
  cell.setAttribute("aria-sort", direction === 1 ? "ascending" : "descending");
  const rows = [...table.tBodies[0].rows];
  rows.sort((a, b) => {
    const x = a.cells[index],
      y = b.cells[index];
    if (!x || !y) return 0;
    if (button.dataset.sort === "number") {
      if (!x.dataset.value) return y.dataset.value ? 1 : 0;
      if (!y.dataset.value) return -1;
      return direction * (Number(x.dataset.value) - Number(y.dataset.value));
    }
    return direction * x.textContent.localeCompare(y.textContent, "ru");
  });
  table.tBodies[0].append(...rows);
});
window.addEventListener("pagehide", () => {
  live?.close();
  clearTimeout(retry);
  clearInterval(polling);
});

document.body.addEventListener("htmx:configRequest", (event) => {
  const { elt, parameters } = event.detail;
  if ((elt.id === "station-filter" || elt.id === "report-filter") && elt.dataset.system) {
    parameters.system_id ||= elt.dataset.system;
  }
  if (elt.id === "operator-board") {
    // Опрос должен обновлять уже показанную систему, даже пока пользователь меняет фильтры.
    parameters.system_id = document.querySelector("[data-stream-system]").dataset.streamSystem;
    const url = new URL(location.href);
    parameters.q = url.searchParams.get("q") || "";
    parameters.problems = url.searchParams.get("problems") || "false";
    parameters.page = url.searchParams.get("page") || "1";
  }
  if (elt.id === "report-filter" && document.querySelector("#operator-dashboard")) {
    const filters = document.querySelector("#station-filter").elements;
    parameters.q = filters.q.value;
    if (filters.problems.checked) parameters.problems = "true";
  }
  if (elt.id === "report-filter" && parameters.days) {
    delete parameters.start;
    delete parameters.end;
    elt.elements.start.disabled = elt.elements.end.disabled = false;
  } else if (elt.id === "report-filter" && parameters.preset === "custom") {
    for (const [name, key] of [["start", "effectiveStart"], ["end", "effectiveEnd"]]) {
      const input = elt.elements[name];
      if (input.value === input.dataset.initialValue) parameters[name] = elt.dataset[key];
    }
  }
});
