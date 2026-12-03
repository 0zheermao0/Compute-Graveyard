import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";

const source = readFileSync(new URL("../src/components/GPUTwin.tsx", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText;
const exports = {};
vm.runInNewContext(compiled, { exports, require: () => ({}) });
const gpu = { index: 0, name: "GPU", utilization: 0, memory_percent: 0 };
const sharing = { gpu_index: 0, occupant_count: 1, unknown_occupant_count: 0,
  max_sharing: 4, selectable: true, external_occupied: false };

for (const change of [{}, { occupant_count: 0, external_occupied: true },
  { occupant_count: 0, unknown_occupant_count: 1 }]) {
  test(`missing owner details never override runtime occupancy: ${JSON.stringify(change)}`, () => {
    const result = exports.buildTwinData([gpu], [], [{ ...sharing, ...change }])[0];
    assert.equal(result.isOccupied, true);
    assert.equal(result.isUnknownOccupancy, true);
  });
}

test("owner details recovering after restart retain occupied state", () => {
  const before = exports.buildTwinData([gpu], [], [sharing])[0];
  const after = exports.buildTwinData([gpu], [{ gpu_index: 0, username: "alice" }], [sharing])[0];
  assert.equal(before.isOccupied, true);
  assert.equal(after.isOccupied, true);
  assert.equal(after.isUnknownOccupancy, false);
});

test("an allocated but idle GPU remains occupied", () => {
  const result = exports.buildTwinData([gpu], [{ gpu_index: 0, username: "alice" }], [sharing])[0];
  assert.equal(result.utilization, 0);
  assert.equal(result.isOccupied, true);
});

test("named system-external containers are distinguishable from missing owner information", () => {
  const result = exports.buildTwinData([gpu], [{ gpu_index: 0, username: "alice" }], [{
    ...sharing, occupant_count: 3, unknown_occupant_count: 2, selectable: false,
    external_occupied: true, external_container_names: ["xingqi", "zjy"],
  }])[0];
  assert.equal(result.isOccupied, true);
  assert.equal(result.occupants[0].name, "alice");
  assert.deepEqual(Array.from(result.externalContainerNames), ["xingqi", "zjy"]);
});

test("a genuinely unallocated GPU stays free", () => {
  const result = exports.buildTwinData([gpu], [], [{ ...sharing, occupant_count: 0 }])[0];
  assert.equal(result.isOccupied, false);
  assert.equal(result.isUnknownOccupancy, false);
  assert.equal(result.mode, "preemptive_ssh");
  assert.equal(result.draining, false);
});

test("queued_batch GPU running a batch job is not misclassified as unknown occupancy", () => {
  const result = exports.buildTwinData([gpu], [], [{
    ...sharing,
    occupant_count: 0,
    selectable: false,
    mode: "queued_batch",
    draining: false,
    active_batch_job_id: 7,
    active_batch_job_name: "resnet50-train",
    active_batch_username: "alice",
  }])[0];
  assert.equal(result.mode, "queued_batch");
  assert.equal(result.isOccupied, true);
  assert.equal(result.isUnknownOccupancy, false);
  assert.equal(result.activeBatchJob.name, "resnet50-train");
  assert.equal(result.activeBatchJob.username, "alice");
});

test("draining queued_batch GPU with active SSH container preserves draining flag", () => {
  const result = exports.buildTwinData([gpu], [{ gpu_index: 0, username: "alice" }], [{
    ...sharing,
    occupant_count: 1,
    selectable: false,
    mode: "queued_batch",
    draining: true,
    drain_reason: "waiting_ssh_exit",
  }])[0];
  assert.equal(result.mode, "queued_batch");
  assert.equal(result.draining, true);
  assert.equal(result.isOccupied, true);
});
