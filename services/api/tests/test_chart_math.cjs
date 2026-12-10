const test = require("node:test");
const assert = require("node:assert/strict");
const {
  average,
  bollinger,
  points,
} = require("../app/web/static/chart-math.js");
test("weighted means distinguish unknown coverage from zero", () => {
  assert.equal(average({ observed_seconds: 0, bikes_seconds: 0 }), null);
  assert.equal(average({ observed_seconds: 600, bikes_seconds: 0 }), 0);
  assert.equal(
    average({ docks_observed_seconds: 300, docks_seconds: 1800 }, "docks"),
    6,
  );
});
test("Bollinger starts at the first observation and restarts after gaps", () => {
  const values = [4, 6, 8, 10, null, 0, 4];
  const { mean, lower, upper } = bollinger(values, 3);
  assert.deepEqual(mean, [4, 5, 6, 8, null, 0, 2]);
  assert.equal(lower[0], 4);
  assert.equal(upper[0], 4);
  assert.equal(lower[1], 3);
  assert.equal(upper[1], 7);
  assert.equal(lower[4], null);
  assert.equal(upper[5], 0);
});

test("EMA uses a 20-point span by default and restarts at the first measured value", () => {
  const { ema } = require("../app/web/static/chart-math.js");
  assert.deepEqual(ema([0, 21, null, 10]), [0, 2, null, 10]);
  assert.deepEqual(ema([4, 8, 10], 3), [4, 6, 8]);
});

test("unobserved time creates a graph gap", () => {
  const result = points([
    {
      bucket_start: "2026-01-01T00:00Z",
      bucket_end: "2026-01-01T00:10Z",
      observed_seconds: 600,
      bikes_seconds: 3000,
    },
    {
      bucket_start: "2026-01-01T01:00Z",
      bucket_end: "2026-01-01T01:10Z",
      observed_seconds: 600,
      bikes_seconds: 600,
    },
  ]);
  assert.deepEqual(result[1], [5, null, 1]);
});

test("comparison aligns shifted buckets without inventing missing coverage", () => {
  const { alignPrevious } = require("../app/web/static/chart-math.js");
  const start = Date.parse("2026-01-01T00:00Z") / 1000;
  const rows = [
    {
      bucket_start: "2026-01-01T00:00Z",
      bucket_end: "2026-01-01T01:00Z",
      observed_seconds: 3600,
      bikes_seconds: 18000,
      docks_seconds: 25200,
      docks_observed_seconds: 3600,
    },
    {
      bucket_start: "2026-01-01T02:00Z",
      bucket_end: "2026-01-01T03:00Z",
      observed_seconds: 0,
      bikes_seconds: 0,
    },
  ];
  assert.deepEqual(
    alignPrevious(
      rows,
      [start + 1800 + 3600, start + 5400 + 3600, start + 9000 + 3600],
      3600,
    ),
    [5, null, null],
  );
  assert.deepEqual(
    alignPrevious(rows, [start + 5400, start + 9000], 3600, "docks"),
    [7, null],
  );
});

test("occupancy needs matching observations of vehicles and free places", () => {
  const full = {
    observed_seconds: 600,
    docks_observed_seconds: 600,
    bikes_seconds: 1800,
    docks_seconds: 5400,
  };
  assert.equal(average(full, "occupancy"), 25);
  assert.equal(average({ ...full, docks_observed_seconds: 300 }, "occupancy"), null);
  assert.equal(average({ ...full, bikes_seconds: 0, docks_seconds: 0 }, "occupancy"), null);
});
