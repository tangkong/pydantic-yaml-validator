const assert = require("assert");
const path = require("path");
const { WorkerClient } = require("../out/worker");
const { modelFromModeline, modelGlobPairs, shortModelName } = require("../out/binding");

const root = path.join(__dirname, "..");
const mk = (over = {}) => new WorkerClient({
  python: "python3", script: path.join(root, "python/pydantic_yaml_worker.py"),
  extraPaths: [path.join(__dirname, "fixtures")], cwd: root, timeoutMs: 2000,
  log: (l) => logs.push(l), ...over,
});
let logs = [];
const GOOD = "# pydantic-model: mypkg.config:TrainConfig\nrun-name: a\nepochs: 3\nbatch_size: 64\noptimizer: {name: adam, lr: 0.001}\nsurrogate: {kind: gp, kernel: rbf}\ninputs: []\n";

(async () => {
  // binding helpers
  assert.strictEqual(modelFromModeline(GOOD), "mypkg.config:TrainConfig");
  assert.strictEqual(modelFromModeline("a: 1\n"), undefined);
  assert.deepStrictEqual(modelGlobPairs({ "a:B": "x/*.yaml", "c:D": ["1", "2"] }), [["a:B", ["x/*.yaml"]], ["c:D", ["1", "2"]]]);
  assert.strictEqual(shortModelName("mypkg.config:TrainConfig"), "TrainConfig");
  assert.strictEqual(shortModelName("mypkg.config.TrainConfig"), "TrainConfig");
  console.log("ok binding helpers");

  const w = mk();
  assert.deepStrictEqual(await w.validate(GOOD, "mypkg.config:TrainConfig"), []);
  console.log("ok valid file -> no diagnostics");

  const bad = GOOD.replace("lr: 0.001", "lr: -2");
  const d = await w.validate(bad, "mypkg.config:TrainConfig");
  assert.strictEqual(d.length, 1);
  assert.strictEqual(d[0].code, "value_error");
  const col = bad.split("\n")[4].indexOf("-2");
  assert.deepStrictEqual(d[0].range, { start: [4, col], end: [4, col + 2] });
  console.log("ok field validator error located:", d[0].message);

  // concurrent requests resolve to their own answers
  const [a, b] = await Promise.all([w.validate(GOOD, "mypkg.config:TrainConfig"), w.validate(bad, "mypkg.config:TrainConfig")]);
  assert.strictEqual(a.length, 0); assert.strictEqual(b.length, 1);
  console.log("ok concurrent requests matched by id");

  // user print() must not corrupt protocol
  const n = await w.validate("x: 1\n", "mypkg.nasty:Noisy");
  assert.deepStrictEqual(n, []);
  assert.ok(logs.some((l) => l.includes("debug print from user code")));
  console.log("ok user print goes to log, not protocol");

  // hanging validator -> timeout -> worker restarts on next call
  await assert.rejects(w.validate("x: 1\n", "mypkg.nasty:Slow"), /timed out/);
  assert.deepStrictEqual(await w.validate(GOOD, "mypkg.config:TrainConfig"), []);
  console.log("ok timeout kills worker, next call recovers");

  // crashing validator -> rejection -> recovery
  await assert.rejects(w.validate("x: 1\n", "mypkg.nasty:Crash"), /exited/);
  assert.deepStrictEqual(await w.validate(GOOD, "mypkg.config:TrainConfig"), []);
  console.log("ok worker crash rejects, next call recovers");
  w.dispose();

  // missing interpreter
  const missing = mk({ python: "/nonexistent/python" });
  await assert.rejects(missing.validate(GOOD, "x:Y"), /could not run/);
  console.log("ok missing interpreter reported");
  console.log("\nALL PASSED");
  process.exit(0);
})().catch((e) => { console.error("FAIL", e); console.error(logs.join("\n")); process.exit(1); });
