// Drives out/extension.js against a hand-written fake of the vscode API.
const Module = require("module");
const path = require("path");

// A `python` inside a fake .pixi env that runs whichever python3 (with pydantic) is on PATH.
function writePythonShim(dest) {
  const real = require("child_process").execFileSync("python3", ["-c", "import sys; print(sys.executable)"]).toString().trim();
  require("fs").writeFileSync(dest, `#!/bin/sh\nexec "${real}" "$@"\n`, { mode: 0o755 });
}
const assert = require("assert");
const minimatch = (glob, rel) => new RegExp("^" + glob.replace(/\./g, "\\.").replace(/\*\*\//g, "(.*/)?").replace(/\*/g, "[^/]*") + "$").test(rel);

const root = path.join(__dirname, "fixtures");
const folder = { uri: { fsPath: root, toString: () => "file://" + root }, name: "fixtures" };
const handlers = {}; const warnings = []; const diags = new Map(); const commands = {};
const settings = { models: { "mypkg.config:TrainConfig": "configs/*.yaml" }, pythonPath: "python3", debounceMs: 50, timeoutMs: 10000 };
const ev = (name) => (fn) => { handlers[name] = fn; return { dispose() {} }; };
class Range { constructor(a, b, c, d) { Object.assign(this, { a, b, c, d }); } }
class Diagnostic { constructor(range, message, severity) { Object.assign(this, { range, message, severity }); } }

class EventEmitter { constructor() { this.fired = 0; this.event = () => ({ dispose() {} }); } fire() { this.fired++; } dispose() {} }
class SemanticTokensLegend { constructor(tokenTypes, tokenModifiers) { Object.assign(this, { tokenTypes, tokenModifiers }); } }
class SemanticTokensBuilder { constructor() { this.data = []; } push(...t) { this.data.push(t); } build() { return { data: this.data }; } }
const semantic = {};
class MarkdownString {
  constructor() { this.value = ""; }
  appendCodeblock(code, lang) { this.value += "```" + lang + "\n" + code + "\n```\n"; return this; }
  appendMarkdown(s) { this.value += s; return this; }
  appendText(s) { this.value += s; return this; }
}
class Hover { constructor(contents, range) { Object.assign(this, { contents, range }); } }
const Uri = { file: (fsPath) => ({ fsPath, scheme: "file" }) };
class CompletionItem { constructor(label, kind) { Object.assign(this, { label, kind }); } }
class SnippetString { constructor(value) { this.value = value; } }

const vscode = {
  Range, Diagnostic, EventEmitter, SemanticTokensLegend, SemanticTokensBuilder, MarkdownString, Hover, Uri, CompletionItem, SnippetString,
  CompletionItemKind: { Field: 4, EnumMember: 19 }, DiagnosticSeverity: { Error: 0, Warning: 1 }, StatusBarAlignment: { Right: 2 },
  RelativePattern: class { constructor(base, pattern) { Object.assign(this, { base, pattern }); } },
  window: {
    createOutputChannel: () => ({ appendLine: (l) => process.env.VERBOSE && console.log("  log:", l), show() {}, dispose() {} }),
    createStatusBarItem: () => ({ show() { this.visible = true; }, hide() { this.visible = false; }, dispose() {} }),
    onDidChangeActiveTextEditor: ev("activeEditor"), activeTextEditor: undefined, showInformationMessage() {}, showWarningMessage: (m) => { warnings.push(m); return Promise.resolve(); },
  },
  languages: {
    createDiagnosticCollection: () => ({ set: (u, d) => diags.set(u.toString(), d), delete: (u) => diags.delete(u.toString()), dispose() {} }),
    registerDocumentSemanticTokensProvider: (selector, provider, legend) => { Object.assign(semantic, { selector, provider, legend }); return { dispose() {} }; },
    registerHoverProvider: (selector, provider) => { semantic.hover = provider; return { dispose() {} }; },
    registerDefinitionProvider: (selector, provider) => { semantic.definition = provider; return { dispose() {} }; },
    registerCompletionItemProvider: (selector, provider) => { semantic.completion = provider; return { dispose() {} }; },
    match: (sel, doc) => (minimatch(sel.pattern.pattern, path.relative(sel.pattern.base.uri.fsPath, doc.uri.fsPath)) ? 10 : 0),
  },
  workspace: {
    workspaceFolders: [folder], textDocuments: [],
    getWorkspaceFolder: () => folder,
    getConfiguration: () => ({ get: (k, d) => (k in settings ? settings[k] : d) }),
    onDidOpenTextDocument: ev("open"), onDidChangeTextDocument: ev("change"), onDidSaveTextDocument: ev("save"),
    onDidCloseTextDocument: ev("close"), onDidChangeConfiguration: ev("config"), onDidChangeWorkspaceFolders: ev("folders"),
    createFileSystemWatcher: () => ({ onDidChange: ev("pyChange"), onDidCreate() {}, onDidDelete() {}, dispose() {} }),
    asRelativePath: (u) => path.relative(root, typeof u === "string" ? u : u.fsPath),
  },
  extensions: { getExtension: () => undefined },
  commands: { registerCommand: (n, f) => { commands[n] = f; return { dispose() {} }; } },
};
const origLoad = Module._load;
Module._load = function (req, ...rest) { return req === "vscode" ? vscode : origLoad.call(this, req, ...rest); };

const mkDoc = (rel, text, version = 1) => {
  const fsPath = path.join(root, rel);
  return { uri: { fsPath, scheme: "file", toString: () => "file://" + fsPath }, languageId: "yaml", version, getText: () => text };
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (pred, ms = 8000) => { const t = Date.now(); while (!pred()) { if (Date.now() - t > ms) throw new Error("timeout waiting"); await sleep(20); } };

const GOOD = "run-name: a\nepochs: 3\nbatch_size: 64\noptimizer: {name: adam, lr: 0.001}\nsurrogate: {kind: gp, kernel: rbf}\ninputs: []\n";
(async () => {
  const ext = require("../out/extension");
  const ctx = { subscriptions: [], asAbsolutePath: (p) => path.join(__dirname, "..", p) };
  ext.activate(ctx);

  // glob binding from settings
  const d1 = mkDoc("configs/train.yaml", GOOD.replace("epochs: 3", "epochs: x"));
  handlers.open(d1);
  await until(() => diags.has(d1.uri.toString()));
  const got = diags.get(d1.uri.toString());
  assert.strictEqual(got.length, 1); assert.strictEqual(got[0].code, "int_parsing"); assert.strictEqual(got[0].source, "pydantic");
  assert.deepStrictEqual([got[0].range.a, got[0].range.b], [1, 8]);
  console.log("ok settings glob binding ->", got[0].message);

  // modeline binding, file outside the glob
  const d2 = mkDoc("elsewhere/x.yaml", "# pydantic-model: mypkg.config:TrainConfig\n" + GOOD);
  handlers.open(d2);
  await until(() => diags.has(d2.uri.toString()));
  assert.strictEqual(diags.get(d2.uri.toString()).length, 0);
  console.log("ok modeline binding, valid file -> 0 diagnostics");

  // unbound yaml -> nothing
  const d3 = mkDoc("other/k8s.yaml", "a: 1\n");
  handlers.open(d3); await sleep(300);
  assert.ok(!diags.has(d3.uri.toString()));
  console.log("ok unbound YAML ignored");

  // debounced typing: only the latest version's result lands
  const v2 = mkDoc("configs/train.yaml", GOOD.replace("lr: 0.001", "lr: -1"), 2);
  const v3 = mkDoc("configs/train.yaml", GOOD, 3);
  handlers.change({ document: v2 }); handlers.change({ document: v3 });
  await until(() => (diags.get(d1.uri.toString()) || [1]).length === 0);
  await sleep(300);
  assert.strictEqual(diags.get(d1.uri.toString()).length, 0);
  console.log("ok debounce keeps only the latest edit");

  // .py change -> restart -> still works
  handlers.pyChange({ fsPath: "mypkg/config.py" });
  vscode.workspace.textDocuments = [mkDoc("configs/train.yaml", GOOD.replace("batch_size: 64", "batch_size: 99999"), 4)];
  await until(() => (diags.get(d1.uri.toString()) || []).some((d) => d.code === "value_error"));
  console.log("ok .py change restarts worker and revalidates open docs");

  // type highlighting: semantic tokens follow the model's declared types
  const noCancel = { isCancellationRequested: false };
  const typed = mkDoc("configs/train.yaml", GOOD.replace("run-name: a", "run-name: 1"), 5);
  const res = await semantic.provider.provideDocumentSemanticTokens(typed, noCancel);
  const named = res.data.map(([l, c, n, t]) => [typed.getText().split("\n")[l].slice(c, c + n), semantic.legend.tokenTypes[t]]);
  assert.deepStrictEqual(named.slice(0, 5), [
    ["1", "pydanticString"], ["3", "pydanticInteger"], ["64", "pydanticInteger"], ["adam", "pydanticEnum"], ["0.001", "pydanticFloat"],
  ]);
  console.log("ok semantic tokens use declared types (run-name: 1 -> string)");
  assert.strictEqual((await semantic.provider.provideDocumentSemanticTokens(d3, noCancel)).data.length, 0);
  settings.typeHighlighting = false;
  assert.strictEqual((await semantic.provider.provideDocumentSemanticTokens(typed, noCancel)).data.length, 0);
  delete settings.typeHighlighting;
  console.log("ok no tokens for unbound YAML or with typeHighlighting off");

  // hover: the type hint of the key under the cursor (GOOD line 3: "optimizer: {name: adam, lr: 0.001}")
  const pos = (line, character) => ({ line, character });
  const hover = await semantic.hover.provideHover(typed, pos(3, 25));
  assert.ok(hover, "expected a hover on 'lr'");
  assert.strictEqual(hover.contents[0].value.split("\n")[1], "Optimizer.lr: float");
  assert.ok(hover.contents[0].value.includes("required"));
  assert.ok(hover.contents[0].value.includes("mypkg/config.py:9"), hover.contents[0].value);
  assert.deepStrictEqual([hover.range.a, hover.range.b, hover.range.c, hover.range.d], [3, 24, 3, 26]);
  assert.strictEqual(await semantic.hover.provideHover(d3, pos(0, 0)), undefined);
  console.log("ok hover shows the field's type hint and where it is declared");

  // go to definition: the field's line in the model source
  const links = await semantic.definition.provideDefinition(typed, pos(3, 24));
  assert.strictEqual(links.length, 1);
  assert.strictEqual(links[0].targetUri.fsPath, path.join(root, "mypkg", "config.py"));
  const declared = require("fs").readFileSync(links[0].targetUri.fsPath, "utf8").split("\n")[links[0].targetSelectionRange.a];
  assert.strictEqual(declared.slice(links[0].targetSelectionRange.b, links[0].targetSelectionRange.d), "lr");
  const modeline = mkDoc("elsewhere/x.yaml", "# pydantic-model: mypkg.config:TrainConfig\n" + GOOD);
  const toClass = await semantic.definition.provideDefinition(modeline, pos(0, 35));
  assert.strictEqual(toClass.length, 1);
  assert.ok(require("fs").readFileSync(toClass[0].targetUri.fsPath, "utf8").split("\n")[toClass[0].targetSelectionRange.a].startsWith("class TrainConfig"));
  console.log("ok go to definition -> field line; on the modeline -> model class");

  // completion: the model's fields, not words from the document
  const partial = mkDoc("configs/train.yaml", "run-name: a\noptimizer:\n  name: adam\n  l\n", 6);
  const fieldItems = await semantic.completion.provideCompletionItems(partial, pos(3, 3), noCancel);
  assert.deepStrictEqual(fieldItems.map((i) => [i.label.label, i.label.description, i.detail, i.insertText.value, i.kind]),
    [["lr", "Optimizer", "float", "lr: $0", 4]]);
  assert.deepStrictEqual([fieldItems[0].range.a, fieldItems[0].range.b, fieldItems[0].range.c, fieldItems[0].range.d], [3, 2, 3, 3]);
  const valueDoc = mkDoc("configs/train.yaml", "optimizer:\n  name: \n", 7);
  const valueItems = await semantic.completion.provideCompletionItems(valueDoc, pos(1, 8), noCancel);
  assert.deepStrictEqual(valueItems.map((i) => [i.label, i.kind]), [["adam", 19], ["sgd", 19]]);
  assert.strictEqual(await semantic.completion.provideCompletionItems(d3, pos(0, 0), noCancel), undefined);
  console.log("ok completion suggests model fields and Literal values; unbound YAML left to VS Code");

  // close clears
  handlers.close(d1); assert.ok(!diags.has(d1.uri.toString()));
  console.log("ok close clears diagnostics");

  // pixi interpreter -> extension runs pixi shell-hook and passes its env to the worker
  const fs = require("fs"), os = require("os");
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "pyd-smoke-"));
  const envBin = path.join(tmp, "proj", ".pixi", "envs", "default", "bin");
  fs.mkdirSync(envBin, { recursive: true });
  writePythonShim(path.join(envBin, "python"));
  fs.mkdirSync(path.join(tmp, "data", "studies", "jitter"), { recursive: true });
  fs.writeFileSync(path.join(tmp, "data", "studies", "jitter", "jitter_pattern.yaml"), "a: 1\n");
  const stub = path.join(tmp, "pixi");
  fs.writeFileSync(stub, "#!/bin/sh\necho '{\"environment_variables\": {\"DATA_ROOT\": \"" + path.join(tmp, "data") + "\"}}'\n");
  fs.chmodSync(stub, 0o755);
  delete process.env.DATA_ROOT;
  const study = mkDoc("studies/s.yaml", "# pydantic-model: mypkg.studies:Study\npattern: $DATA_ROOT/studies/jitter/jitter_pattern.yaml\n", 1);

  settings.activatePixi = false;
  settings.pythonPath = path.join(envBin, "python");
  handlers.config({ affectsConfiguration: () => true });
  handlers.open(study);
  await until(() => (diags.get(study.uri.toString()) || []).length === 1);
  assert.strictEqual(diags.get(study.uri.toString())[0].code, "validator-exception");
  console.log("ok activatePixi=false reproduces the $DATA_ROOT failure");

  settings.activatePixi = true; settings.pixiPath = stub;
  handlers.config({ affectsConfiguration: () => true });
  handlers.open(study);
  await until(() => (diags.get(study.uri.toString()) || [1]).length === 0);
  console.log("ok pixi interpreter -> shell-hook env reaches validators");

  settings.pixiPath = path.join(tmp, "missing-pixi");
  settings.env = { DATA_ROOT: path.join(tmp, "data") };
  handlers.config({ affectsConfiguration: () => true });
  handlers.open(study);
  await sleep(500);
  await until(() => (diags.get(study.uri.toString()) || [1]).length === 0);
  assert.ok(warnings.some((w) => w.includes("pixi activation failed")), warnings.join("|"));
  console.log("ok broken pixi path warns, pydanticYaml.env still applies");

  ext.deactivate();
  console.log("\nALL PASSED");
  process.exit(0);
})().catch((e) => { console.error("FAIL", e); process.exit(1); });
