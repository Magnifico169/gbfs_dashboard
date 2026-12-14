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
const preferencePrefix = "gbfs:v1:" + document.body.dataset.preferenceOwner + ":" + location.pathname + ":";
const preferences = new Map();

function preference(key) {
  if (!preferences.has(key)) {
    try {
      preferences.set(key, JSON.parse(localStorage.getItem(preferencePrefix + key)));
    } catch {
      return null;
    }
  }
  return preferences.get(key);
}

function savePreference(key, value) {
  preferences.set(key, value);
  try {
    localStorage.setItem(preferencePrefix + key, JSON.stringify(value));
  } catch {
    // При недоступном хранилище выбор действует до закрытия страницы.
  }
}

const chartSettings = {
  metric: null,
  style: "line",
  color: "#087f72",
  comparisonColor: "#6f75a9",
  comparisonStyle: "line",
  comparisonWidth: "2",
  comparisonLineType: "dashed",
  lineWidth: "2",
  lineType: "solid",
  trend: false,
  nextDay: false,
  ema: true,
};
const linePatterns = { solid: [], dashed: [8, 5], dotted: [2, 4] };
const disclosureStates = new WeakMap();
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
function chartDateTime(zone, seconds = false) {
  return new Intl.DateTimeFormat("ru-RU", {
    timeZone: zone, day: "2-digit", month: "2-digit", year: "numeric",
    hour: "2-digit", minute: "2-digit", ...(seconds ? {second: "2-digit"} : {}),
  });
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
  const dateOnly = element.hasAttribute("data-date-only");
  const demand = element.dataset.kind === "demand";
  const hourLabel = hour => String(hour).padStart(2, "0") + ":00";
  const calendarDate = new Intl.DateTimeFormat("ru-RU", { timeZone: zone });
  const minutesFormat = chartDateTime(zone);
  const secondsFormat = chartDateTime(zone, true);
  let fullRange;
  const minimumSpan = demand ? 1 : time ? 60 : 1 / 60;
  const reset = document.createElement("button");
  reset.type = "button";
  reset.className = "chart-reset";
  reset.textContent = "Сбросить масштаб";
  reset.disabled = true;

  function zoomRange(_, min, max) {
    if (demand && !fullRange) return [-0.5, 23.5];
    if (!fullRange || max - min >= minimumSpan) return [min, max];
    const span = Math.min(minimumSpan, fullRange.max - fullRange.min);
    const left = Math.max(fullRange.min, Math.min((min + max - span) / 2, fullRange.max - span));
    return [left, left + span];
  }
  function tickLabel(plot, value) {
    if (value == null) return "—";
    if (demand) return hourLabel(value);
    const span = plot.scales.x.max - plot.scales.x.min;
    const zoomed = fullRange && span < fullRange.max - fullRange.min;
    const showSeconds = zoomed && span <= (time ? 3600 : 1);
    if (!time) {
      if (span >= 1 && Number.isInteger(value)) return String(value);
      const seconds = Math.round(value * 3600);
      return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
        .slice(0, showSeconds ? 3 : 2).map(n => String(n).padStart(2, "0")).join(":");
    }
    const instant = new Date(value * 1000);
    return dateOnly && (!zoomed || span >= 86400) ? calendarDate.format(instant)
      : (showSeconds ? secondsFormat : minutesFormat).format(instant);
  }
  const width = () => Math.max(180, element.clientWidth);
  const height = () => parseInt(getComputedStyle(element).getPropertyValue("--plot-height"), 10) || 280;
  const seriesKey = (label) => "legend:" + element.dataset.kind + ":" + label;
  const shown = series.map(s => preference(seriesKey(s.preferenceId || s.label)) !== false);
  function plotData() {
    if (!byStation(element)) return data;
    const totals = Array(data[0].length).fill(0);
    return [data[0], ...series.map((s, index) => {
      const row = data[index + 1];
      if (!s.stationValues || !shown[index]) return row;
      return row.map((value, i) => value == null ? null : (totals[i] += value));
    })];
  }
  const plot = new uPlot(
    {
      width: width(),
      height: height(),
      scales: {
        x: { time, range: zoomRange },
        ...(percent ? { y: { range: (_, min, max) => [Math.min(0, min), Math.max(100, max)] } }
          : demand || byStation(element) ? { y: { range: (_, min, max) => [Math.min(0, min), Math.max(1, max * 1.05)] } } : {}),
      },
      series: [
        {
          label: demand ? "Местное время" : time ? (dateOnly ? "Дата" : "Время") : "Час",
          value: (plot, value) => demand && value != null
            ? hourLabel(value) + "–" + hourLabel(value + 1)
            : tickLabel(plot, value),
        },
        ...series.map((s, index) => ({
          ...s,
          show: shown[index],
          spanGaps: false,
          value: (_, v, _seriesIndex, point) => {
            const value = s.stationValues ? s.stationValues[point] : v;
            if (value == null) return "—";
            if (demand) return value.toLocaleString("ru-RU", { maximumFractionDigits: 2 });
            return value.toFixed(2) + (percent ? "%" : "");
          },
        })),
      ],
      hooks: {
        ready: [plot => {
          const { min, max } = plot.scales.x;
          fullRange = { min, max };
          const legend = plot.root.querySelector(".u-legend");
          const cell = legend.createTFoot().insertRow().insertCell();
          cell.append(reset, chartViews.get(element).controls);
          reset.addEventListener("click", () => plot.setScale("x", { ...fullRange }));
        }],
        setScale: [(plot, key) => {
          if (key === "x" && fullRange) {
            reset.disabled = plot.scales.x.min === fullRange.min && plot.scales.x.max === fullRange.max;
          }
        }],
        setSeries: [(plot, index, options) => {
          if (index > 0 && typeof options.show === "boolean") {
            shown[index - 1] = options.show;
            if (series[index - 1].stationValues) {
              const { min, max } = plot.scales.x;
              plot.setData(plotData(), false);
              plot.setScale("x", { min, max });
            }
            savePreference(seriesKey(series[index - 1].preferenceId || series[index - 1].label), options.show);
          }
        }],
      },
      axes: [
        {
          values: (plot, ticks) => ticks.map(value => tickLabel(plot, value)),
          ...(demand ? { incrs: [1, 2, 3, 4, 6, 12, 24], space: 48, size: 40 } : { space: 140, size: 65 }),
        },
        { values: percent ? (_, ticks) => ticks.map((value) => value + "%") : undefined },
      ],
    },
    plotData(),
    element,
  );
  const observer = new ResizeObserver(() =>
    plot.setSize({ width: width(), height: height() }),
  );
  observer.observe(element);
  instances.set(element, () => {
    observer.disconnect();
    const controls = chartViews.get(element)?.controls;
    if (controls && element.isConnected) element.after(controls);
    plot.destroy();
  });
}
function styledSeries(label, color, style, width, lineType, overlap) {
  if (style === "bars") {
    return { label, stroke: color, fill: overlap ? color + "66" : color, width: 0,
      paths: uPlot.paths.bars({ size: [0.8, 24] }) };
  }
  return { label, stroke: color, width: Number(width), dash: linePatterns[lineType] };
}
function chartOptionEnabled(element, option) {
  return element.closest(".availability-panel")?.querySelector(`[data-chart-setting="${option}"]`)?.checked === true;
}

function byStation(element) {
  return element.hasAttribute("data-all-stations") && (chartSettings.metric || element.dataset.defaultMetric) !== "occupancy";
}

function stationBars(slot, numberOfSlots, ends, stationValues) {
  return (plot, seriesIndex, first, last) => {
    const path = new Path2D();
    const [times] = plot.data;
    const values = plot.data[seriesIndex];
    for (let i = first; i <= last; i++) {
      if (values[i] == null) continue;
      const end = ends.get(times[i]);
      if (end == null) continue;
      const startX = plot.valToPos(times[i], "x", true);
      const interval = plot.valToPos(end, "x", true) - startX;
      const width = interval * 0.88 / numberOfSlots;
      const x = startX + 0.06 * interval + slot * width;
      const top = plot.valToPos(values[i], "y", true);
      const bottomValue = stationValues ? values[i] - stationValues[i] : 0;
      const bottom = plot.valToPos(bottomValue, "y", true);
      path.rect(x, top, width * 0.94, bottom - top);
    }
    return { fill: path };
  };
}

const stationColors = ["#087f72", "#bc6426", "#506bc0", "#963c74", "#6a8125", "#247baf", "#995641", "#7655aa"];
function stationColor(index) {
  if (index < stationColors.length) return stationColors[index];
  return "hsl(" + ((index * 137.508) % 360).toFixed(3) + " 64% 38%)";
}

const chartViews = new WeakMap();

function drawChart(element) {
  let view = chartViews.get(element);
  if (!view) {
    const reportForm = document.querySelector("#report-filter");
    const controls = document.querySelector("#chart-period-controls").content.firstElementChild.cloneNode(true);
    element.after(controls);
    view = { controls, base: JSON.parse(document.getElementById(element.dataset.chart).textContent),
      dateOnly: element.hasAttribute("data-date-only"), override: null };
    chartViews.set(element, view);
    const fields = controls.elements;
    const saved = preference("chart-period:" + element.dataset.kind);
    fields.chartPeriod.value = saved?.preset || "";
    fields.firstDay.value = saved?.first || reportForm.elements.start.value.slice(0, 10);
    fields.lastDay.value = saved?.last || reportForm.elements.end.value.slice(0, 10);
    function showDateFields() {
      const custom = fields.chartPeriod.value === "custom";
      controls.querySelector("[data-chart-dates]").hidden = !custom;
      fields.firstDay.disabled = fields.lastDay.disabled = !custom;
      fields.lastDay.min = fields.firstDay.value;
    }
    showDateFields();
    controls.addEventListener("change", event => {
      showDateFields();
      if (event.target === fields.chartPeriod && fields.chartPeriod.value !== "custom") {
        applyChartPeriod(element, view);
      }
    });
    controls.addEventListener("submit", event => {
      event.preventDefault();
      applyChartPeriod(element, view);
    });
    if (fields.chartPeriod.value || byStation(element) || chartOptionEnabled(element, "nextDay")) applyChartPeriod(element, view);
  }
  renderChart(element, view.override || view.base);
}

async function applyChartPeriod(element, view) {
  view.controller?.abort();
  const controller = new AbortController();
  view.controller = controller;
  const form = document.querySelector("#report-filter");
  const fields = view.controls.elements;
  const preset = fields.chartPeriod.value;
  const status = view.controls.querySelector("[data-chart-status]");
  const key = "chart-period:" + element.dataset.kind;
  let payload = null;
  try {
    const reference = chartOptionEnabled(element, "nextDay");
    if (preset || reference || byStation(element)) {
      status.textContent = "Загрузка…";
      const url = new URL(form.action);
      const params = new URLSearchParams(form.dataset.selection ? JSON.parse(form.dataset.selection) : {});
      for (const field of ["days", "start", "end"]) params.delete(field);
      params.set("preset", preset || "custom");
      if (!preset) {
        params.set("start", view.base.report.start);
        params.set("end", view.base.report.end);
      }
      if (byStation(element)) params.set("by_station", "true");
      if (reference) params.set("next_day", "true");
      if (preset === "custom") params.set("days", fields.firstDay.value + "/" + fields.lastDay.value);
      url.search = params;
      const response = await fetch(url, { signal: controller.signal, headers: { "X-Chart-Kind": element.dataset.kind } });
      if (!response.ok) throw new Error();
      payload = await response.json();
    }
    if (!element.isConnected || controller.signal.aborted) return;
    view.override = payload;
    element.toggleAttribute("data-date-only", payload?.dates_only ?? view.dateOnly);
    savePreference(key, preset ? { preset, first: fields.firstDay.value, last: fields.lastDay.value } : null);
    status.textContent = "";
    instances.get(element)?.();
    instances.delete(element);
    element.replaceChildren();
    renderChart(element, payload || view.base);
    if (element.dataset.kind === "report") {
      const panel = element.closest(".availability-panel");
      const title = panel.querySelector("[data-chart-period-title]");
      title.textContent = (preset ? fields.chartPeriod : form.elements.preset).selectedOptions[0].textContent;
      const stamps = (payload || view.base).previous;
      const dates = panel.querySelector("[data-comparison-dates]");
      if (dates && stamps?.end) dates.textContent = [stamps.start, stamps.end]
        .map(t => chartDateTime(element.dataset.timezone).format(new Date(t))).join(" — ");
      const help = panel.querySelector("[data-history-help]");
      if (help) help.hidden = Boolean((payload || view.base).report.series.length);
    }
  } catch (error) {
    if (controller.signal.aborted || !element.isConnected) return;
    status.textContent = "Не удалось загрузить период. Проверьте даты и повторите выбор.";
    fields.chartPeriod.value = preference(key)?.preset || "";
    view.controls.querySelector("[data-chart-dates]").hidden = fields.chartPeriod.value !== "custom";
  }
}

function renderChart(element, payload) {
  const kind = element.dataset.kind;
  const report = payload.report;
  if (kind === "demand") {
    chart(
      element,
      [Array.from({ length: 24 }, (_, i) => i), report.departures],
      [{ label: "Забрали за период, шт.", fill: "#087f72", width: 0, points: { show: false },
        paths: uPlot.paths.bars({ size: [0.8, 40] }) }],
      false,
    );
    return;
  }
  if (kind === "report") {
    const { color, comparisonColor, lineWidth, lineType } = chartSettings;
    const style = element.hasAttribute("data-all-stations") ? "line" : chartSettings.style;
    const trend = chartOptionEnabled(element, "trend");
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
    const data = [time];
    const series = [];
    const panel = element.closest(".availability-panel");
    const grouped = byStation(element);
    const ends = new Map();
    const scope = panel.querySelector("[data-chart-scope]");
    if (element.hasAttribute("data-all-stations")) {
      scope.textContent = grouped ? metricLabels[metric] + " по станциям, всего за интервал" : "Общая занятость станций";
    }
    let comparisonBars;
    if (grouped) {
      if (!report.stations) return;
      const field = document.querySelector("#report-filter").elements.station_id;
      const stations = Array.from(field.options).filter(option => option.value)
        .sort((a, b) => a.value.localeCompare(b.value));
      const hasComparisonBars = previous && chartSettings.comparisonStyle === "bars";
      const slots = hasComparisonBars ? 2 : 1;
      values = Array(time.length).fill(null);
      if (!report.series.length && previous) {
        for (const row of previous.series) ends.set(Date.parse(row.bucket_start) / 1000 + shift, Date.parse(row.bucket_end) / 1000 + shift);
      }
      for (const row of report.series) {
        ends.set(Date.parse(row.bucket_start) / 1000, Date.parse(row.bucket_end) / 1000);
      }
      const indices = new Map(time.map((stamp, i) => [stamp, i]));
      const samples = new Map(Object.entries(report.stations));
      stations.forEach((option, slot) => {
        const color = stationColor(slot);
        const label = option.dataset.name || option.textContent.trim();
        const stationValues = Array(time.length).fill(null);
        for (const [stamp, bikes_seconds, observed_seconds, docks_seconds, docks_observed_seconds] of samples.get(option.value) || []) {
          const index = indices.get(Math.trunc(stamp * 1000) / 1000);
          if (index !== undefined) stationValues[index] = chartMath.average({
            bikes_seconds, observed_seconds, docks_seconds, docks_observed_seconds,
          }, metric);
        }
        stationValues.forEach((value, i) => { if (value !== null) values[i] = (values[i] ?? 0) + value; });
        data.push(stationValues);
        series.push({ label, preferenceId: "station:" + document.querySelector("#report-filter").dataset.system + ":" + option.value,
          fill: color, stroke: color, width: 0, points: { show: false }, stationValues, paths: stationBars(0, slots, ends, stationValues) });
      });
      if (hasComparisonBars) comparisonBars = stationBars(1, slots, ends);
    } else {
      data.push(values);
      series.push(styledSeries(metricLabels[metric], color, style, lineWidth, lineType, trend || previous));
    }
    if (trend) {
      const bands = chartMath.bollinger(values);
      data.push(bands.mean, bands.lower, bands.upper);
      series.push(
        { label: "Среднее за 20 точек", stroke: "#a86d27" },
        { label: "Нижняя граница", stroke: "#34473e", width: 2, dash: [5, 4] },
        { label: "Верхняя граница", stroke: "#34473e", width: 2, dash: [5, 4] },
      );
    }
    if (chartOptionEnabled(element, "ema")) {
      data.push(chartMath.ema(values));
      series.push({ label: "EMA (20)", stroke: "#9b4657", width: 2 });
    }
    if (previous) {
      // Сопоставляем покрывающие корзины на общей относительной шкале.
      data.push(chartMath.alignPrevious(previous.series, time, shift, grouped ? metric + "_total" : metric));
      const comparison = styledSeries("Период сравнения", comparisonColor, chartSettings.comparisonStyle,
        chartSettings.comparisonWidth, chartSettings.comparisonLineType, true);
      if (comparisonBars) comparison.paths = comparisonBars;
      series.push(comparison);
    }
    const ref = payload.reference;
    const note = element.closest(".availability-panel").querySelector("[data-reference-note]");
    note.hidden = !ref;
    if (ref) {
      const formatDay = iso => iso.split("-").reverse().join(".");
      const [referenceTime, referenceValues] = chartMath.points(ref.series, grouped ? metric + "_total" : metric);
      const start = Date.parse(ref.start) / 1000, end = Date.parse(ref.end) / 1000;
      if (referenceTime[0] !== start) {
        referenceTime.unshift(start);
        referenceValues.unshift(null);
      }
      referenceTime.push(end);
      referenceValues.push(Date.parse(ref.series.at(-1)?.bucket_end) / 1000 === end ? referenceValues.at(-1) : null);
      const historicalLength = time.length;
      const touches = !grouped && Date.parse(report.series.at(-1)?.bucket_end) / 1000 === start;
      for (const row of data.slice(1)) {
        const lastValue = row.at(-1);
        row.push(...Array(referenceTime.length).fill(null));
        if (touches) row[historicalLength] = lastValue;
      }
      time.push(...referenceTime);
      data.push([...Array(historicalLength).fill(null), ...referenceValues]);
      const dayRange = (first, last) => first && first !== last ? formatDay(first) + " – " + formatDay(last) : formatDay(last);
      const sourceDates = dayRange(ref.source_start_day, ref.source_day);
      series.push({ label: "Прошлая неделя · " + sourceDates, stroke: "#79538a", dash: [4, 4], width: 2 });
      note.textContent = dayRange(ref.target_start_day, ref.target_day) + " · " +
        (referenceValues.some(v => v !== null) ? "данные за " : "нет наблюдений за ") + sourceDates;
    }
    if (grouped && !ref && ends.has(time.at(-1))) {
      time.push(ends.get(time.at(-1)));
      for (const values of data.slice(1)) values.push(null);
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
    const panel = element.closest(".panel");
    panel.querySelector("[data-forecast-empty]").hidden = Boolean(points.length);
    panel.querySelector("[data-forecast-info]").textContent = points.length
      ? "Расчёт " + new Date(report.forecast.anchor).toLocaleString("ru-RU", {timeZone: element.dataset.timezone}) + ", история " + report.forecast.history_days + " дней." : "";
    if (!points.length) return;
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
let chartNavigation = false;

function focusOperatorChart() {
  const panel = document.getElementById("operator-chart");
  panel?.focus({ preventScroll: true });
  panel?.scrollIntoView({ block: "start" });
}

function selectChartStation(id) {
  const field = document.getElementById("chart-station");
  if (!field) return;
  if (field.value === id) {
    focusOperatorChart();
    return;
  }
  field.value = id;
  if (field.value !== id) return;
  chartNavigation = true;
  field.dispatchEvent(new Event("change", { bubbles: true }));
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
  const mapStations = new Map();
  for (const group of markers.values()) {
    const point = [group[0].lat, group[0].lon];
    bounds.push(point);
    const hasFresh = group.some((row) => row.quality === "fresh");
    const hasEmptyStation = group.some((row) => row.empty);
    const marker = L.circleMarker(point, {
      radius: group.length > 1 ? 8 : 5,
      weight: 1,
      fillOpacity: 0.85,
      color: !hasFresh ? "#858d8b" : hasEmptyStation ? "#b77927" : "#087f72",
    }).addTo(map);
    for (const row of group) mapStations.set(row.station_id, { row, group, marker });
    if (group.length === 1) {
      marker.bindTooltip(document.createTextNode(group[0].name));
      marker.on("click", () => selectChartStation(group[0].station_id));
    } else {
      const popup = document.createElement("div");
      popup.className = "station-map-links";
      for (const row of group) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "quiet";
        button.textContent = row.name;
        button.addEventListener("click", () => selectChartStation(row.station_id));
        popup.append(button);
      }
      marker.bindPopup(popup);
    }
  }
  element.addEventListener("station-counts", event => {
    for (const update of event.detail) {
      const match = mapStations.get(update.id);
      if (!match) continue;
      Object.assign(match.row, { quality: update.quality, empty: update.empty });
      const fresh = match.group.some(row => row.quality === "fresh");
      match.marker.setStyle({ color: !fresh ? "#858d8b" : match.group.some(row => row.empty) ? "#b77927" : "#087f72" });
      if (element.dataset.problems === "True" && !match.group.some(row => row.empty)) match.marker.remove();
      else if (!map.hasLayer(match.marker)) match.marker.addTo(map);
    }
  });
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
  const chart = document.querySelector('[data-kind="report"]');
  const colorField = document.querySelector("[data-series-color]");
  if (chart && colorField) colorField.hidden = byStation(chart);
  for (const input of document.querySelectorAll("[data-line-control]")) {
    input.disabled = input.dataset.lineControl === "comparison" ? chartSettings.comparisonStyle === "bars"
      : chart?.hasAttribute("data-all-stations") ? byStation(chart) : chartSettings.style === "bars";
  }
}

const listViews = new Map();
let listWindowId = 0;

function initializeListWindows() {
  for (const list of document.querySelectorAll("[data-list-window]")) {
    if (instances.has(list)) continue;
    const name = list.dataset.listWindow;
    const view = listViews.get(name) || { expanded: preference("list:" + name) === true, top: 0, left: 0 };
    listViews.set(name, view);
    list.id ||= "list-window-" + ++listWindowId;
    list.tabIndex = 0;
    if (!list.hasAttribute("aria-label") && !list.hasAttribute("aria-labelledby")) {
      list.setAttribute("aria-label", name);
      if (list.tagName === "DIV") list.setAttribute("role", "region");
    }
    const button = document.createElement("button");
    button.type = "button";
    button.className = "quiet list-size-button";
    button.setAttribute("aria-controls", list.id);
    list.before(button);
    function updateSize() {
      list.dataset.expanded = String(view.expanded);
      const action = view.expanded ? "Свернуть" : "Развернуть";
      button.textContent = action;
      button.setAttribute("aria-label", action + " — " + name);
      button.setAttribute("aria-expanded", String(view.expanded));
      button.hidden = !view.expanded && list.scrollHeight <= list.clientHeight + 1;
    }
    button.addEventListener("click", () => {
      view.expanded = !view.expanded;
      savePreference("list:" + name, view.expanded);
      updateSize();
    });
    updateSize();
    list.scrollTop = list.closest("#admin-list") ? 0 : view.top;
    list.scrollLeft = view.left;
    list.addEventListener("scroll", () => {
      view.top = list.scrollTop;
      view.left = list.scrollLeft;
    }, { passive: true });
    const observer = new ResizeObserver(updateSize);
    observer.observe(list);
    instances.set(list, () => observer.disconnect());
  }
}

let activeHelp;

function positionHelp() {
  if (!activeHelp?.isConnected) return;
  const tip = activeHelp.querySelector(".help-text");
  if (!tip.matches(":popover-open")) return;
  const anchor = activeHelp.getBoundingClientRect();
  const left = Math.max(8, Math.min(anchor.left, document.documentElement.clientWidth - tip.offsetWidth - 8));
  const top = anchor.bottom + tip.offsetHeight > window.innerHeight - 8
    ? Math.max(8, anchor.top - tip.offsetHeight) : anchor.bottom;
  tip.style.left = left + "px";
  tip.style.top = top + "px";
}

function showHelp(event) {
  const button = event.target.closest?.(".help-trigger");
  if (!button) return;
  activeHelp = button.closest(".ui-help");
  activeHelp.querySelector(".help-text").showPopover();
  positionHelp();
}
function leaveHelp(event) {
  const help = event.target.closest?.(".ui-help");
  if (help && !help.contains(event.relatedTarget)) {
    help.querySelector(".help-text").hidePopover();
    if (activeHelp === help) activeHelp = null;
  }
}
document.addEventListener("pointerover", showHelp);
document.addEventListener("focusin", showHelp);
document.addEventListener("pointerout", leaveHelp);
document.addEventListener("focusout", leaveHelp);
window.addEventListener("resize", positionHelp);
document.addEventListener("scroll", positionHelp, true);

function noticePreference(input) {
  return "notice:" + JSON.stringify([input.closest("#operator-attention").dataset.system, input.dataset.station]);
}

function setNoticeRead(input, checked, at) {
  savePreference(noticePreference(input), checked ? { id: input.dataset.noticeId, at } : null);
}

const noticeLifetime = 5 * 60 * 1000;
let noticeTimer;

function updateNotices() {
  clearTimeout(noticeTimer);
  const panel = document.getElementById("operator-attention");
  if (!panel) return;
  const now = Date.now();
  let nextExpiry = Infinity;
  let visible = 0;
  let readCount = 0;
  for (const input of panel.querySelectorAll("[data-notice-id]")) {
    const key = noticePreference(input);
    let read = preference(key);
    // Earlier versions stored only the message ID.
    if (read === input.dataset.noticeId) {
      read = { id: read, at: now };
      savePreference(key, read);
    }
    input.checked = read?.id === input.dataset.noticeId && Number.isFinite(read.at);
    const expires = input.checked ? read.at + noticeLifetime : Infinity;
    const row = input.closest("li");
    row.classList.toggle("is-read", input.checked);
    row.hidden = expires <= now;
    if (!row.hidden) {
      visible++;
      if (input.checked) readCount++;
      nextExpiry = Math.min(nextExpiry, expires);
    }
  }
  const all = panel.querySelector("[data-read-all]");
  if (all) {
    all.checked = visible > 0 && readCount === visible;
    all.indeterminate = readCount > 0 && readCount < visible;
  }
  const count = panel.querySelector("[data-notice-count]");
  count.textContent = String(visible);
  count.hidden = !visible;
  const list = panel.querySelector("[data-notice-list]");
  if (list) list.hidden = !visible;
  panel.querySelector("[data-notice-empty]").hidden = Boolean(visible);
  if (Number.isFinite(nextExpiry)) {
    noticeTimer = setTimeout(updateNotices, Math.max(0, nextExpiry - Date.now()));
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

  for (const select of document.querySelectorAll('select[name="system_id"], select[name="station_id"]')) {
    const label = select.id === "chart-station" ? "Станция для графика"
      : select.name === "system_id" ? "Система" : "Станция";
    initializeSearch(select, select, label);
  }
  const stationQuery = document.querySelector("#station-filter [name=q]");
  if (stationQuery) {
    const stations = document.querySelector('select[name="station_id"]');
    initializeSearch(stationQuery, stations, "Найти станцию");
  }

  for (const details of document.querySelectorAll("details[data-disclosure]")) {
    if (disclosureStates.has(details)) continue;
    const saved = preference("disclosure:" + details.dataset.disclosure);
    if (typeof saved === "boolean") details.open = saved;
    disclosureStates.set(details, details.open);
  }
  updateNotices();
  initializeListWindows();

  const timezone = document.querySelector("[data-system-timezone]")?.dataset.systemTimezone;
  if (timezone) document.querySelector("[data-footer-timezone]").textContent = timezone;

  const filter = document.querySelector("#report-filter");
  if (filter && !filter.elements.start.hasAttribute("data-initial-value")) {
    for (const name of ["start", "end"]) {
      const input = filter.elements[name];
      input.dataset.initialValue = input.value;
    }
    for (const input of document.querySelectorAll("[data-chart-setting]")) {
      const key = input.dataset.chartSetting;
      const saved = preference("chart:" + key);
      const valid = input.type === "checkbox" ? typeof saved === "boolean"
        : input.type === "color" ? typeof saved === "string" && /^#[0-9a-f]{6}$/i.test(saved)
        : Array.from(input.options).some((option) => option.value === saved);
      if (valid) chartSettings[key] = saved;
      const value = chartSettings[key];
      if (value === null) continue;
      if (input.type === "checkbox") input.checked = value;
      else input.value = value;
    }
    updateLineControls();
  }
  drawVisualizations();

  const system = document.querySelector("[data-stream-system]")?.dataset.streamSystem;
  if (filter?.dataset.priorityStations) {
    if (live) { live.close(); live = null; streamSystem = null; clearTimeout(retry); }
    startStationUpdates(filter);
  } else {
    stopStationUpdates();
    if (system && system !== streamSystem) connect(system);
  }
}
const operatorRefreshMs = 60_000;
let stationUpdates;
function stopStationUpdates() {
  if (!stationUpdates) return;
  stationUpdates.controller.abort();
  clearInterval(stationUpdates.fast);
  clearInterval(stationUpdates.slow);
  stationUpdates = null;
}

function startStationUpdates(form) {
  if (stationUpdates?.form === form) return;
  stopStationUpdates();
  const controller = new AbortController();
  const priority = new Set(JSON.parse(form.dataset.priorityStations));
  const url = new URL(form.action + "/station-updates");
  url.search = new URLSearchParams(appliedReportFilters(form));
  const active = () => form.isConnected && !controller.signal.aborted;
  let fastPending = false, slowPending = false;

  async function fetchBatch(ids) {
    const response = await fetch(url, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(ids), signal: controller.signal,
    });
    if (response.status === 401) { await renew(); return; }
    if (!response.ok) throw new Error();
    const batch = await response.json();
    if (!active()) return;
    const field = form.elements.station_id;
    const options = new Map(Array.from(field.options, option => [option.value, option]));
    for (const row of batch.stations) {
      const option = options.get(row.id);
      if (option) option.dataset.count = row.count;
    }
    field.dispatchEvent(new Event("refresh-options"));
    if (batch.load) {
      document.querySelector("#current-load").outerHTML = batch.load;
    }
  }
  async function refresh(fast) {
    if (!active() || (fast ? fastPending : slowPending)) return;
    if (fast) fastPending = true; else slowPending = true;
    try {
      if (fast) await fetchBatch([...priority]);
      else {
        const others = Array.from(form.elements.station_id.options, o => o.value).filter(id => id && !priority.has(id));
        for (let i = 0; i < others.length && active(); i += 100) await fetchBatch(others.slice(i, i + 100));
      }
    } catch (error) {
      if (active()) message("Не удалось обновить станции. Повторим при следующем обновлении.");
    } finally {
      if (fast) fastPending = false; else slowPending = false;
    }
  }
  stationUpdates = {
    form,
    controller,
    fast: setInterval(() => refresh(true), 10_000),
    slow: setInterval(() => refresh(false), 60_000),
  };
  refresh(true);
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
  // Уведомления о новой версии могут приходить подряд.
  let pending;
  live.addEventListener("delta", () => {
    clearTimeout(pending);
    pending = setTimeout(update, Math.max(0, 3000 - (Date.now() - (lastUpdate || 0))));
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
      "Нет связи с потоком. Используется опрос раз в минуту; последнее обновление: " +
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
function appliedReportFilters(form) {
  const selection = JSON.parse(form.dataset.selection);
  if (selection.preset === "custom" && form.dataset.calendarDays) {
    delete selection.start;
    delete selection.end;
    selection.days = form.dataset.calendarDays;
  }
  return selection;
}

function restoreReportFilters(form) {
  const applied = appliedReportFilters(form);
  const saved = preference("report");
  const historyNavigation = performance.getEntriesByType("navigation")[0]?.type === "back_forward";
  if (location.search || historyNavigation || !saved || typeof saved !== "object" || Array.isArray(saved)) {
    savePreference("report", applied);
    return;
  }
  const filters = { ...applied };
  const fields = form.elements;
  const hasOption = (select, value) =>
    Array.from(select.options).some((option) => !option.disabled && option.value === value);
  const system = fields.system_id;
  if (system?.options && hasOption(system, saved.system_id)) filters.system_id = saved.system_id;
  if (filters.system_id === saved.system_id && typeof saved.station_id === "string") {
    if (filters.system_id !== applied.system_id || hasOption(fields.station_id, saved.station_id)) {
      filters.station_id = saved.station_id;
    }
  }
  if (hasOption(fields.preset, saved.preset)) {
    if (saved.preset !== "custom") filters.preset = saved.preset;
    else if (typeof saved.days === "string" && /^\d{4}-\d{2}-\d{2}\/\d{4}-\d{2}-\d{2}$/.test(saved.days)) {
      Object.assign(filters, { preset: "custom", days: saved.days });
    } else if (typeof saved.start === "string" && typeof saved.end === "string" &&
               Date.parse(saved.start) < Date.parse(saved.end)) {
      Object.assign(filters, { preset: "custom", start: saved.start, end: saved.end });
    }
  }
  filters.compare = saved.compare === "true" ? "true" : "false";
  if (JSON.stringify(filters) === JSON.stringify(applied)) {
    savePreference("report", applied);
    return;
  }
  htmx.trigger(form, "refresh-report", { restoreFilters: filters });
}

document.addEventListener("DOMContentLoaded", () => {
  initialize();
  const form = document.querySelector("#report-filter");
  if (form) restoreReportFilters(form);
  polling = setInterval(() => { if (streamSystem) document.body.dispatchEvent(new Event("refresh-board")); }, operatorRefreshMs);
});
let focusedFilter;
document.body.addEventListener("htmx:afterSwap", (event) => {
  initialize();
  const form = document.querySelector("#report-filter");
  if (form && ["analytics", "operator-dashboard"].includes(event.detail.target.id)) {
    savePreference("report", appliedReportFilters(form));
    if (chartNavigation) focusOperatorChart();
    chartNavigation = false;
  }
  if (focusedFilter) {
    const form = document.querySelector("#report-filter");
    const control = document.querySelector('[data-search-for="' + focusedFilter + '"]') || form?.elements[focusedFilter];
    control?.focus({ preventScroll: true });
    focusedFilter = null;
  }
});
document.body.addEventListener("htmx:historyRestore", () => {
  initialize();
  const form = document.querySelector("#report-filter");
  if (form) savePreference("report", appliedReportFilters(form));
});
function applyBoardDelta(board, patch) {
  const panel = board.querySelector("#operator-stations");
  if (!board.isConnected || panel.dataset.boardVersion !== patch.base) return;
  const select = document.querySelector("#chart-station");
  if (patch.options) {
    const options = new Map(Array.from(select.options, option => [option.value, option]));
    for (const id of patch.deleted) options.get(id)?.remove();
    for (const [id, [name, address, count]] of Object.entries(patch.options)) {
      const option = options.get(id) || new Option("", id);
      Object.assign(option.dataset, { name, address, count });
      option.textContent = name + " · " + count;
      if (!option.parentNode) select.add(option);
    }
    const sorted = Array.from(select.options).slice(1).sort((a, b) =>
      a.dataset.name.localeCompare(b.dataset.name, "ru"));
    const selected = select.value;
    select.append(...sorted);
    select.value = selected;
  }
  if (patch.pagination) {
    panel.querySelector(".section-title span").textContent = patch.matched + " найдено";
    panel.querySelector(".pagination").outerHTML = patch.pagination;
  }
  for (const option of select.options) {
    if (!Object.hasOwn(patch.counts, option.value)) continue;
    option.dataset.count = patch.counts[option.value];
    option.textContent = option.dataset.name + " · " + option.dataset.count;
  }
  select.dispatchEvent(new Event("refresh-options"));

  const tbody = panel.querySelector("tbody");
  const rows = new Map(Array.from(tbody.querySelectorAll("tr[data-station-row]"),
    row => [row.dataset.stationRow, row]));
  for (const [id, html] of Object.entries(patch.rows)) {
    const template = document.createElement("template");
    template.innerHTML = html;
    const row = template.content.firstElementChild;
    rows.get(id)?.replaceWith(row);
    rows.set(id, row);
  }
  if (patch.order) tbody.replaceChildren(...patch.order.map(id => rows.get(id)));
  for (const [id, row] of rows) {
    if (Object.hasOwn(patch.times, id)) {
      const [checked, reported, label] = patch.times[id];
      row.dataset.checked = checked || "";
      row.dataset.reported = reported || "";
      row.cells[3].querySelector("small").textContent = label;
    }
    const measured = Math.min(Date.parse(row.dataset.checked), Date.parse(row.dataset.reported));
    const age = Math.max(0, Date.parse(patch.as_of) - measured) / 60000;
    row.cells[3].firstChild.textContent = (Number.isFinite(age) ? age.toFixed(1) : "—") + " мин ";
  }
  const mapData = board.querySelector("#map-data");
  if (mapData && (patch.markers.length || patch.removed.length)) {
    const markers = new Map(JSON.parse(mapData.textContent).map(row => [row.station_id, row]));
    const rebuild = patch.removed.length || patch.markers.some(row => {
      const prev = markers.get(row.station_id);
      return !prev || row.lat !== prev.lat || row.lon !== prev.lon;
    });
    for (const id of patch.removed) markers.delete(id);
    for (const row of patch.markers) markers.set(row.station_id, row);
    mapData.textContent = JSON.stringify([...markers.values()]).replaceAll("<", "\\u003c");
    const map = board.querySelector(".station-map");
    if (rebuild) {
      instances.get(map)?.();
      instances.delete(map);
      delete map.dataset.initialized;
      map.classList.remove("map-empty");
      map.replaceChildren();
      drawVisualizations();
    } else {
      map.dispatchEvent(new CustomEvent("station-counts", {
        detail: patch.markers.map(row => ({ ...row, id: row.station_id })),
      }));
    }
  }
  for (const [field, selector] of Object.entries({
    overview: "#operator-board .overview-summary", summary: "#station-summary", load: "#current-load",
    events: ".event-list", attention: "#operator-attention",
  })) {
    if (!patch[field]) continue;
    const element = document.querySelector(selector);
    if (field === "events") element.previousElementSibling?.closest(".list-size-button")?.remove();
    element.outerHTML = patch[field];
  }
  panel.dataset.boardVersion = patch.version;
  clean();
  updateNotices();
  initializeListWindows();
}

document.body.addEventListener("htmx:beforeSwap", (event) => {
  const { target, xhr } = event.detail;
  if (target?.id === "operator-board" && xhr.status === 200 &&
      xhr.getResponseHeader("Content-Type")?.includes("application/json")) {
    event.detail.shouldSwap = false;
    try {
      applyBoardDelta(target, JSON.parse(xhr.responseText));
    } catch {
      // После сбоя применения восстанавливаем цельный снимок при следующем запросе.
      target.querySelector("#operator-stations")?.removeAttribute("data-board-version");
      message("Не удалось применить изменения. Повторим при следующем обновлении.");
    }
    return;
  }
  const report = ["analytics", "operator-dashboard"].includes(event.detail.target?.id);
  if (report && document.activeElement?.form?.id === "report-filter") {
    focusedFilter = document.activeElement.dataset.searchFor || document.activeElement.name;
  }
  if (event.detail.xhr.status >= 400) {
    if (report) chartNavigation = false;
    focusedFilter = null;
    event.detail.shouldSwap = false;
    const request = event.detail.requestConfig;
    const restored = request.triggeringEvent?.detail?.restoreFilters;
    if (restored && [403, 404, 422].includes(event.detail.xhr.status)) {
      const form = document.querySelector("#report-filter");
      if (event.detail.xhr.status === 404 && restored.station_id) {
        queueMicrotask(() => htmx.trigger(form, "refresh-report", {
          restoreFilters: { ...restored, station_id: "" },
        }));
      } else {
        savePreference("report", appliedReportFilters(form));
        message("Сохранённые фильтры больше недоступны. Показан доступный отчёт.");
      }
      return;
    }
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
  delete dialog.dataset.rangeStart;
  dialog.querySelector("#calendar-instruction").textContent = "Выберите день. Для периода выберите ещё одну дату.";
  renderCalendar(dialog, new Date(dialog.dataset.month + "-01T00:00:00Z"));
  dialog.showModal();
  dialog.querySelector('[data-calendar-date="' + date + '"]:enabled')?.focus();
}

function selectCalendarDate(dialog, date) {
  if (!dialog.dataset.rangeStart) {
    dialog.dataset.rangeStart = dialog.dataset.endDate = date;
    const label = calendarDayLabel.format(new Date(date + "T00:00:00Z"));
    dialog.querySelector("#calendar-instruction").textContent = label + " — нажмите «Готово» для одного дня или выберите вторую дату.";
    renderCalendar(dialog, new Date(dialog.dataset.month + "-01T00:00:00Z"));
    dialog.querySelector('.calendar-days [aria-pressed="true"]').focus();
    return;
  }

  dialog.dataset.endDate = date;
  dialog.close();
}

document.addEventListener("close", (event) => {
  const dialog = event.target;
  if (dialog.id !== "report-calendar" || !dialog.dataset.rangeStart) return;
  const days = [dialog.dataset.rangeStart, dialog.dataset.endDate].sort().join("/");
  delete dialog.dataset.rangeStart;
  const form = document.querySelector("#report-filter");
  const fields = form.elements;
  clearTimeout(reportTimer);
  fields.days.value = days;
  fields.days.disabled = false;
  fields.preset.value = "custom";
  fields.start.disabled = fields.end.disabled = true;
  htmx.trigger(form, "refresh-report");
}, true);

let reportTimer;
document.addEventListener("change", (event) => {
  const input = event.target;
  const form = input.form;
  if (input.matches("[data-read-all]")) {
    const now = Date.now();
    const messages = input.closest("[data-notice-list]").querySelectorAll("li:not([hidden]) [data-notice-id]");
    for (const message of messages) {
      if (message.checked !== input.checked) setNoticeRead(message, input.checked, now);
    }
    updateNotices();
  } else if (input.matches("[data-notice-id]")) {
    setNoticeRead(input, input.checked, Date.now());
    updateNotices();
  } else if (input.matches("[data-poll-toggle]")) {
    form.elements.poll_interval_s.disabled = !input.checked;
  } else if (form?.id === "report-filter") {
    clearTimeout(reportTimer);
    const fields = form.elements;
    if (["preset", "start", "end"].includes(input.name)) fields.days.disabled = true;
    if (input.name === "preset") {
      fields.start.disabled = fields.end.disabled = input.value !== "custom";
    }
    if (input.name === "system_id") {
      fields.station_id.value = "";
      fields.station_id.disabled = input.value !== form.dataset.system;
      document.querySelector('[data-search-for="station_id"]').disabled = fields.station_id.disabled;
    }
    const update = () => {
      if (form.isConnected && form.reportValidity()) htmx.trigger(form, "refresh-report");
    };
    if (input.name === "start" || input.name === "end") reportTimer = setTimeout(update, 250);
    else update();
  } else if (form?.matches("[data-auto-submit]")) {
    form.requestSubmit();
  }
});
document.addEventListener("input", (event) => {
  const input = event.target;
  if (!input.matches("[data-chart-setting]")) return;
  chartSettings[input.dataset.chartSetting] = input.type === "checkbox" ? input.checked : input.value;
  savePreference("chart:" + input.dataset.chartSetting, chartSettings[input.dataset.chartSetting]);
  updateLineControls();
  const chart = document.querySelector('[data-kind="report"]');
  if (input.dataset.chartSetting === "nextDay" || (input.dataset.chartSetting === "metric" && chart.hasAttribute("data-all-stations"))) {
    const view = chartViews.get(chart);
    if (view) applyChartPeriod(chart, view);
    return;
  }
  instances.get(chart)?.();
  instances.delete(chart);
  chart.replaceChildren();
  delete chart.dataset.initialized;
  drawVisualizations();
});
document.addEventListener("toggle", (event) => {
  const details = event.target;
  if (!disclosureStates.has(details) || !details.isConnected) return;
  if (disclosureStates.get(details) !== details.open) {
    savePreference("disclosure:" + details.dataset.disclosure, details.open);
    disclosureStates.set(details, details.open);
  }
  if (details.open && details.matches("[data-report-details]")) drawVisualizations();
}, true);
document.addEventListener("click", (event) => {
  const settings = document.querySelector(".chart-settings[open]");
  if (settings && !settings.contains(event.target)) {
    settings.open = false;
  }
}, true);
document.addEventListener("click", (event) => {
  const station = event.target.closest("a[data-chart-station]");
  if (station && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
    event.preventDefault();
    selectChartStation(station.dataset.chartStation);
    return;
  }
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
  const calendarAction = event.target.closest("[data-calendar-date], [data-calendar-step], [data-calendar-done]");
  if (calendarAction) {
    const dialog = calendarAction.closest("dialog");
    if (calendarAction.hasAttribute("data-calendar-done")) {
      dialog.close();
    } else if (calendarAction.dataset.calendarStep) {
      const month = new Date(dialog.dataset.month + "-01T00:00:00Z");
      month.setUTCMonth(month.getUTCMonth() + Number(calendarAction.dataset.calendarStep));
      renderCalendar(dialog, month);
    } else {
      selectCalendarDate(dialog, calendarAction.dataset.calendarDate);
    }
    return;
  }
  if (event.target.closest("[data-reload]")) {
    if (document.querySelector("#operator-board")) document.body.dispatchEvent(new Event("refresh-board"));
    else location.reload();
  }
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
  stopStationUpdates();
});

document.body.addEventListener("htmx:configRequest", (event) => {
  const { elt, parameters, triggeringEvent } = event.detail;
  if (elt.id === "report-filter") {
    const restored = triggeringEvent?.detail?.restoreFilters;
    if (restored) {
      // Заменяем адрес начальной страницы после успешного восстановления.
      elt.removeAttribute("hx-push-url");
      elt.setAttribute("hx-replace-url", "true");
      Object.assign(parameters, restored);
      return;
    }
    elt.removeAttribute("hx-replace-url");
    elt.setAttribute("hx-push-url", "true");
  }
  if ((elt.id === "station-filter" || elt.id === "report-filter") && elt.dataset.system) {
    parameters.system_id ||= elt.dataset.system;
  }
  if (elt.id === "operator-board") {
    const version = elt.querySelector("#operator-stations")?.dataset.boardVersion;
    if (version) event.detail.headers["X-Board-Version"] = version;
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
