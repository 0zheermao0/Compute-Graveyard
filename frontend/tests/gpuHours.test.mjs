import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";

const source = readFileSync(new URL("../src/api/gpuHours.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS },
}).outputText;

function loadModule(fetcherImpl = async () => ({})) {
  const exports = {};
  vm.runInNewContext(compiled, {
    exports,
    require: () => ({ fetcher: fetcherImpl }),
  });
  return exports;
}

test("formatGpuHours formats integers and decimals cleanly", () => {
  const { formatGpuHours } = loadModule();
  assert.equal(formatGpuHours(700), "700");
  assert.equal(formatGpuHours(12.5), "12.5");
  assert.equal(formatGpuHours(12.345), "12.35");
  assert.equal(formatGpuHours(0), "0");
  assert.equal(formatGpuHours(NaN), "0");
});

test("gpuHoursUsagePercent clamps to [0, 100] and handles zero quota", () => {
  const { gpuHoursUsagePercent } = loadModule();
  assert.equal(gpuHoursUsagePercent({ used_hours: 350, total_quota_hours: 700 }), 50);
  assert.equal(gpuHoursUsagePercent({ used_hours: 900, total_quota_hours: 700 }), 100);
  assert.equal(gpuHoursUsagePercent({ used_hours: 0, total_quota_hours: 0 }), 0);
  assert.equal(gpuHoursUsagePercent({ used_hours: 1, total_quota_hours: 0 }), 100);
});

test("fetchMyGpuHours and performDailyCheckin call expected endpoints", async () => {
  const calls = [];
  const mod = loadModule(async (path, opts) => {
    calls.push({ path, method: opts?.method ?? "GET" });
    return { ok: true };
  });
  await mod.fetchMyGpuHours();
  await mod.fetchMyGpuHours(true);
  await mod.performDailyCheckin();
  assert.deepEqual(calls, [
    { path: "/gpu-hours/me", method: "GET" },
    { path: "/gpu-hours/me?include_ledger=true", method: "GET" },
    { path: "/gpu-hours/checkin", method: "POST" },
  ]);
});
