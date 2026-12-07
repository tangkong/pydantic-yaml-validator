// Tests pixi activation and the env setting, with a stub `pixi` (real pixi is not available here).
const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");

// A `python` inside a fake .pixi env that runs whichever python3 (with pydantic) is on PATH.
function writePythonShim(dest) {
  const real = require("child_process").execFileSync("python3", ["-c", "import sys; print(sys.executable)"]).toString().trim();
  require("fs").writeFileSync(dest, `#!/bin/sh\nexec "${real}" "$@"\n`, { mode: 0o755 });
}
const { pixiEnvOf, findPixi, pixiActivationEnv, expandVars, applyUserEnv } = require("../out/environment");
const { WorkerClient } = require("../out/worker");

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "pyd-env-"));
const project = path.join(tmp, "my-project");
const envBin = path.join(project, ".pixi", "envs", "default", "bin");
fs.mkdirSync(envBin, { recursive: true });
writePythonShim(path.join(envBin, "python"));
const dataRoot = path.join(tmp, "shared-data");
fs.mkdirSync(path.join(dataRoot, "studies", "jitter"), { recursive: true });
fs.writeFileSync(path.join(dataRoot, "studies", "jitter", "jitter_pattern.yaml"), "a: 1\n");

// stub pixi: records its argv, prints documented --json shape
const argsLog = path.join(tmp, "pixi-args.json");
const stub = path.join(tmp, "pixi");
fs.writeFileSync(stub, `#!/usr/bin/env python3
import json, sys
json.dump(sys.argv[1:], open(${JSON.stringify(argsLog)}, "w"))
if "--fail" in sys.argv or "broken" in sys.argv:
    sys.stderr.write("Error: x  could not find pixi.toml\\n"); sys.exit(1)
print(json.dumps({"environment_variables": {"DATA_ROOT": ${JSON.stringify(dataRoot)}, "CONDA_PREFIX": "/x", "PIXI_ENVIRONMENT_NAME": "default"}}))
`);
fs.chmodSync(stub, 0o755);

(async () => {
  // path parsing, including the user's macOS layout and a named env
  assert.deepStrictEqual(pixiEnvOf("/home/user/src/my-project/.pixi/envs/default/bin/python"),
    { projectRoot: "/home/user/src/my-project", envName: "default" });
  assert.deepStrictEqual(pixiEnvOf("C:\\p\\.pixi\\envs\\cuda\\python.exe"), { projectRoot: "C:\\p", envName: "cuda" });
  assert.strictEqual(pixiEnvOf("/usr/bin/python3"), undefined);
  assert.strictEqual(pixiEnvOf("/p/.venv/bin/python"), undefined);
  console.log("ok pixiEnvOf");

  // finding pixi
  assert.strictEqual(findPixi("/explicit/pixi", {}), "/explicit/pixi");
  assert.strictEqual(findPixi(undefined, { PATH: tmp }), stub);
  assert.strictEqual(findPixi(undefined, { PATH: "/nope", PIXI_HOME: "/nope" }), undefined);
  console.log("ok findPixi");

  // expansion
  assert.strictEqual(expandVars("${workspaceFolder}/data:${env:HOME}:${env:UNSET_X}", "/ws", { HOME: "/h" }), "/ws/data:/h:");
  const e = applyUserEnv({ A: "1", DROP: "x" }, { B: "${env:A}2", DROP: null, C: "${env:B}3" }, "/ws");
  assert.deepStrictEqual(e, { A: "1", B: "12", C: "123" });
  console.log("ok expandVars / applyUserEnv (ordered, null removes)");

  // calling the stub
  const vars = await pixiActivationEnv(stub, project, "default", process.env, 5000);
  assert.strictEqual(vars.DATA_ROOT, dataRoot);
  assert.deepStrictEqual(JSON.parse(fs.readFileSync(argsLog)),
    ["shell-hook", "--json", "--frozen", "--manifest-path", project, "--environment", "default"]);
  console.log("ok pixiActivationEnv passes documented flags and parses output");
  await assert.rejects(pixiActivationEnv(stub, project, "broken", process.env, 5000), /could not find pixi.toml/);
  console.log("ok pixi failure surfaces stderr");

  // end to end: the user's failure, then the fix
  const yaml = "pattern: $DATA_ROOT/studies/jitter/jitter_pattern.yaml\n";
  const python = path.join(envBin, "python");
  const base = { python, script: path.join(__dirname, "..", "python/pydantic_yaml_worker.py"),
    extraPaths: [path.join(__dirname, "fixtures")], cwd: project, timeoutMs: 10000, log: () => {} };
  const env0 = { ...process.env }; delete env0.DATA_ROOT;

  const before = new WorkerClient({ ...base, env: env0 });
  const d0 = await before.validate(yaml, "mypkg.studies:Study");
  before.dispose();
  assert.strictEqual(d0[0].code, "validator-exception");
  assert.ok(d0[0].message.includes("my-project/$DATA_ROOT/studies"), d0[0].message);
  console.log("ok reproduces:", d0[0].message.split(" (")[0]);

  const after = new WorkerClient({ ...base, env: { ...env0, ...vars } });
  assert.deepStrictEqual(await after.validate(yaml, "mypkg.studies:Study"), []);
  after.dispose();
  console.log("ok with pixi activation env -> valid");

  const viaSetting = new WorkerClient({ ...base, env: applyUserEnv(env0, { DATA_ROOT: dataRoot }, project) });
  assert.deepStrictEqual(await viaSetting.validate(yaml, "mypkg.studies:Study"), []);
  viaSetting.dispose();
  console.log("ok with pydanticYaml.env -> valid");

  console.log("\nALL PASSED");
  process.exit(0);
})().catch((e) => { console.error("FAIL", e); process.exit(1); });
