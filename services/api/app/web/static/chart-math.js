/* Общая математика графиков: неизвестное не превращается в ноль. */
(function (root) {
  function average(row, field = "bikes") {
    if (field === "bikes_total" || field === "docks_total") return row[field] ?? null;
    if (field === "occupancy") {
      const covered = row.observed_seconds;
      const difference = Math.abs(covered - row.docks_observed_seconds);
      const places = row.bikes_seconds + row.docks_seconds;
      return covered > 0 && difference <= covered * 1e-9 && places > 0
        ? 100 * row.bikes_seconds / places
        : null;
    }
    const coverage =
      row[field === "docks" ? "docks_observed_seconds" : "observed_seconds"];
    return coverage > 0 ? row[field + "_seconds"] / coverage : null;
  }
  function bollinger(values, window = 20) {
    const mean = [],
      lower = [],
      upper = [];
    const sample = [];
    for (const value of values) {
      if (!Number.isFinite(value)) {
        sample.length = 0;
        mean.push(null);
        lower.push(null);
        upper.push(null);
        continue;
      }
      sample.push(value);
      if (sample.length > window) sample.shift();
      const center = sample.reduce((a, b) => a + b, 0) / sample.length;
      const sd = Math.sqrt(
        sample.reduce((a, b) => a + (b - center) ** 2, 0) / sample.length,
      );
      mean.push(center);
      lower.push(center - 2 * sd);
      upper.push(center + 2 * sd);
    }
    return { mean, lower, upper };
  }
  function ema(values, window = 20) {
    const alpha = 2 / (window + 1);
    let previous = null;
    return values.map(value => {
      if (!Number.isFinite(value)) previous = null;
      else previous = previous === null ? value : previous + alpha * (value - previous);
      return previous;
    });
  }
  function points(rows, field = "bikes") {
    const time = [],
      values = [];
    let previousEnd = null;
    for (const row of rows) {
      const start = Date.parse(row.bucket_start) / 1000;
      if (previousEnd !== null && start > previousEnd) {
        time.push(previousEnd);
        values.push(null);
      }
      time.push(start);
      values.push(average(row, field));
      previousEnd = Date.parse(row.bucket_end) / 1000;
    }
    return [time, values];
  }
  function alignPrevious(rows, times, shift, field = "bikes") {
    let index = 0;
    return times.map((time) => {
      const original = time - shift;
      while (
        index < rows.length &&
        Date.parse(rows[index].bucket_end) / 1000 <= original
      )
        index++;
      const row = rows[index];
      return row && Date.parse(row.bucket_start) / 1000 <= original
        ? average(row, field)
        : null;
    });
  }
  const api = { average, bollinger, ema, points, alignPrevious };
  if (typeof module !== "undefined") module.exports = api;
  else root.chartMath = api;
})(globalThis);
