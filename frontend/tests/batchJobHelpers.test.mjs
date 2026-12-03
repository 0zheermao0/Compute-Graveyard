import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";

function loadTsModule(relPath) {
  const source = readFileSync(new URL(relPath, import.meta.url), "utf8");
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  vm.runInNewContext(compiled, { exports, require: () => ({}) });
  return exports;
}

const applyModal = loadTsModule("../src/components/ApplyModal.tsx");
const submitBatch = loadTsModule("../src/components/SubmitBatchJobModal.tsx");

test("ApplyModal sharingChoice blocks queued_batch GPUs for SSH", () => {
  const res = applyModal.sharingChoice(
    { gpu_index: 0, occupant_count: 0, max_sharing: 4, selectable: false, mode: "queued_batch", draining: false },
    true,
  );
  assert.equal(res.selectable, false);
  assert.equal(res.state, "unavailable");
  assert.match(res.detail, /排队任务专用卡/);
});

test("ApplyModal sharingChoice blocks preemptive_ssh GPU draining an active batch job", () => {
  const res = applyModal.sharingChoice(
    {
      gpu_index: 1,
      occupant_count: 0,
      max_sharing: 4,
      selectable: false,
      mode: "preemptive_ssh",
      draining: true,
      active_batch_job_id: 12,
      active_batch_job_name: "eval-run",
    },
    true,
  );
  assert.equal(res.selectable, false);
  assert.match(res.detail, /eval-run/);
});

test("validateBatchJobDraft enforces spec constraints", () => {
  const policy = {
    default_image: "lab-image:latest",
    allowed_images: ["lab-image:latest"],
    allow_custom_image: false,
    default_timeout_hours: 24,
    max_timeout_hours: 72,
    max_queued_jobs_per_user: 5,
    max_running_jobs_per_user: 2,
    mem_gb_per_gpu: 32,
    user_max_gpus: 2,
    user_queued_jobs: 0,
    user_running_jobs: 0,
    cluster_queued_jobs: 0,
    cluster_running_jobs: 0,
    nodes: [
      { node_id: "local", node_name: "Local", is_local: true, online: true, schedulable: true, batch_gpu_indices: [0, 1], total_batch_gpus: 2, free_batch_gpus: 2, busy_batch_gpus: 0, draining_batch_gpus: 0, queued_count: 0, running_count: 0 },
    ],
  };
  const baseDraft = {
    name: "exp-1",
    placement_mode: "local",
    node_id: "local",
    gpu_count: 1,
    image: "lab-image:latest",
    conda_env: "",
    setup_commands: "",
    script_mode: "inline",
    script_path: "",
    inline_script: "echo ok",
    working_dir: "",
    output_dir: "",
    extract_paths_text: "",
    timeout_hours: 2,
    env_rows: [],
  };

  assert.equal(submitBatch.validateBatchJobDraft(baseDraft, policy), null);
  assert.match(submitBatch.validateBatchJobDraft({ ...baseDraft, output_dir: "../bad" }, policy), /相对路径/);
  assert.match(submitBatch.validateBatchJobDraft({ ...baseDraft, script_mode: "workspace_path", script_path: "a.py", placement_mode: "auto" }, policy), /指定具体节点/);
  assert.match(submitBatch.validateBatchJobDraft({ ...baseDraft, gpu_count: 4 }, policy), /暂无满足/);
});
