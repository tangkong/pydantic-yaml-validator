import * as fs from "fs";
import * as path from "path";
import * as vscode from "vscode";
import { modelFromModeline, modelGlobPairs, shortModelName } from "./binding";
import { applyUserEnv, findPixi, pixiActivationEnv, pixiEnvOf } from "./environment";
import { TypeKind, WireCompletion, WireDiagnostic, WireInfo, WireTarget, WorkerClient } from "./worker";

const SECTION = "pydanticYaml";

let output: vscode.OutputChannel;
let diagnostics: vscode.DiagnosticCollection;
let statusItem: vscode.StatusBarItem;
let workerScript: string;

/** One worker per workspace folder, since folders can use different environments. */
const workers = new Map<string, Promise<WorkerClient>>();
/** Latest document version sent for validation, so stale results are dropped. */
const latestVersion = new Map<string, number>();
const debounceTimers = new Map<string, NodeJS.Timeout>();
let restartTimer: NodeJS.Timeout | undefined;

function log(line: string) {
  output.appendLine(`[${new Date().toLocaleTimeString()}] ${line}`);
}

function config(scope?: vscode.ConfigurationScope) {
  return vscode.workspace.getConfiguration(SECTION, scope);
}

// --------------------------------------------------------------------------- //
// Which model applies to a document
// --------------------------------------------------------------------------- //

function folderFor(doc: vscode.TextDocument): vscode.WorkspaceFolder | undefined {
  return vscode.workspace.getWorkspaceFolder(doc.uri) ?? vscode.workspace.workspaceFolders?.[0];
}

function resolveModel(doc: vscode.TextDocument): { model: string; source: string } | undefined {
  const fromModeline = modelFromModeline(doc.getText());
  if (fromModeline) {
    return { model: fromModeline, source: "modeline" };
  }
  const folder = vscode.workspace.getWorkspaceFolder(doc.uri);
  if (!folder) {
    return undefined;
  }
  const pairs = modelGlobPairs(config(folder).get<Record<string, string | string[]>>("models"));
  for (const [model, globs] of pairs) {
    for (const glob of globs) {
      const pattern = new vscode.RelativePattern(folder, glob.replace(/^\/+/, ""));
      if (vscode.languages.match({ pattern }, doc) > 0) {
        return { model, source: `setting (${glob})` };
      }
    }
  }
  return undefined;
}

function isCandidate(doc: vscode.TextDocument): boolean {
  return doc.languageId === "yaml" && (doc.uri.scheme === "file" || doc.uri.scheme === "untitled");
}

// --------------------------------------------------------------------------- //
// Python interpreter discovery
// --------------------------------------------------------------------------- //

async function pythonFromPythonExtension(folder?: vscode.WorkspaceFolder): Promise<string | undefined> {
  const ext = vscode.extensions.getExtension("ms-python.python");
  if (!ext) {
    return undefined;
  }
  try {
    const api: any = ext.isActive ? ext.exports : await ext.activate();
    const envs = api?.environments;
    if (envs?.getActiveEnvironmentPath) {
      const envPath = envs.getActiveEnvironmentPath(folder?.uri);
      const resolved = await envs.resolveEnvironment(envPath);
      const exe = resolved?.executable?.uri?.fsPath;
      if (exe) {
        return exe;
      }
    }
    const exec = api?.settings?.getExecutionDetails?.(folder?.uri)?.execCommand;
    if (Array.isArray(exec) && exec.length === 1) {
      return exec[0];
    }
  } catch (err) {
    log(`could not query the Python extension: ${err}`);
  }
  return undefined;
}

function pythonFromProjectEnv(folder?: vscode.WorkspaceFolder): string | undefined {
  if (!folder) {
    return undefined;
  }
  const win = process.platform === "win32";
  const candidates = [
    path.join(".pixi", "envs", "default", win ? "python.exe" : path.join("bin", "python")),
    path.join(".venv", win ? path.join("Scripts", "python.exe") : path.join("bin", "python")),
  ];
  for (const rel of candidates) {
    const full = path.join(folder.uri.fsPath, rel);
    if (fs.existsSync(full)) {
      return full;
    }
  }
  return undefined;
}

async function resolvePython(folder?: vscode.WorkspaceFolder): Promise<string> {
  const configured = config(folder).get<string>("pythonPath")?.trim();
  if (configured) {
    return folder ? configured.replace("${workspaceFolder}", folder.uri.fsPath) : configured;
  }
  return (
    (await pythonFromPythonExtension(folder)) ??
    pythonFromProjectEnv(folder) ??
    (process.platform === "win32" ? "python" : "python3")
  );
}

// --------------------------------------------------------------------------- //
// Workers
// --------------------------------------------------------------------------- //

function folderKey(folder?: vscode.WorkspaceFolder) {
  return folder?.uri.toString() ?? "<no-folder>";
}

function getWorker(folder?: vscode.WorkspaceFolder): Promise<WorkerClient> {
  const key = folderKey(folder);
  let worker = workers.get(key);
  if (!worker) {
    worker = createWorker(folder);
    workers.set(key, worker);
  }
  return worker;
}

async function createWorker(folder?: vscode.WorkspaceFolder): Promise<WorkerClient> {
  const cfg = config(folder);
  const root = folder?.uri.fsPath ?? process.cwd();
  const extraPaths = [root];
  if (fs.existsSync(path.join(root, "src"))) {
    extraPaths.push(path.join(root, "src"));
  }
  for (const p of cfg.get<string[]>("extraPaths") ?? []) {
    extraPaths.push(path.isAbsolute(p) ? p : path.join(root, p));
  }
  const python = await resolvePython(folder);
  const timeoutMs = cfg.get<number>("timeoutMs") ?? 60000;
  const env = await buildEnv(python, root, cfg, timeoutMs);
  return new WorkerClient({
    python,
    script: workerScript,
    extraPaths,
    cwd: root,
    timeoutMs,
    env,
    log: (line) => log(folder ? `${folder.name}: ${line}` : line),
  });
}

/**
 * The worker's environment: VS Code's own environment, then pixi's activation
 * (when the interpreter is a pixi env), then the `pydanticYaml.env` setting.
 */
async function buildEnv(
  python: string,
  root: string,
  cfg: vscode.WorkspaceConfiguration,
  timeoutMs: number,
): Promise<NodeJS.ProcessEnv> {
  let env: NodeJS.ProcessEnv = { ...process.env };
  const pixiEnv = pixiEnvOf(python);
  if (pixiEnv && cfg.get<boolean>("activatePixi", true)) {
    const pixi = findPixi(cfg.get<string>("pixiPath")?.trim() || undefined, env);
    if (!pixi) {
      warnOnce(
        "pixi-missing",
        "Pydantic YAML: the interpreter is a pixi environment but the pixi executable was not found, so " +
          "pixi activation variables are not set. Set 'pydanticYaml.pixiPath'.",
      );
    } else {
      try {
        const vars = await pixiActivationEnv(pixi, pixiEnv.projectRoot, pixiEnv.envName, env, timeoutMs);
        const changed = Object.keys(vars).filter((k) => env[k] !== vars[k]);
        env = { ...env, ...vars };
        // names only: values can hold secrets
        log(`pixi activation (${pixiEnv.envName}) set ${changed.length} variables: ${changed.sort().join(", ")}`);
      } catch (err: any) {
        warnOnce("pixi-failed", `Pydantic YAML: pixi activation failed, continuing without it. ${err.message}`);
      }
    }
  }
  const userEnv = cfg.get<Record<string, string | null>>("env");
  if (userEnv && Object.keys(userEnv).length) {
    env = applyUserEnv(env, userEnv, root);
    log(`pydanticYaml.env set: ${Object.keys(userEnv).join(", ")}`);
  }
  return env;
}

const warned = new Set<string>();
function warnOnce(key: string, message: string) {
  log(message);
  if (!warned.has(key)) {
    warned.add(key);
    void vscode.window.showWarningMessage(message);
  }
}

function disposeWorkers() {
  for (const w of workers.values()) {
    void w.then((client) => client.dispose());
  }
  workers.clear();
}

function restartWorkers(reason: string) {
  log(`restarting workers: ${reason}`);
  disposeWorkers();
  revalidateAll();
  semanticTokensChanged.fire(); // model or settings may have changed the declared types
}

function scheduleRestart(reason: string) {
  if (restartTimer) {
    clearTimeout(restartTimer);
  }
  restartTimer = setTimeout(() => restartWorkers(reason), 300);
}

// --------------------------------------------------------------------------- //
// Validation
// --------------------------------------------------------------------------- //

function toDiagnostic(d: WireDiagnostic): vscode.Diagnostic {
  const range = new vscode.Range(d.range.start[0], d.range.start[1], d.range.end[0], d.range.end[1]);
  const severity = d.severity === "warning" ? vscode.DiagnosticSeverity.Warning : vscode.DiagnosticSeverity.Error;
  const diag = new vscode.Diagnostic(range, d.message, severity);
  diag.source = "pydantic";
  diag.code = d.code;
  return diag;
}

async function validateDocument(doc: vscode.TextDocument) {
  if (!isCandidate(doc) || !config(doc.uri).get<boolean>("enable", true)) {
    return;
  }
  const key = doc.uri.toString();
  const binding = resolveModel(doc);
  if (!binding) {
    diagnostics.delete(doc.uri);
    return;
  }
  const version = doc.version;
  latestVersion.set(key, version);
  const folder = folderFor(doc);
  try {
    const worker = await getWorker(folder);
    const wire = await worker.validate(doc.getText(), binding.model, config(folder).get<string>("yamlLoader") || undefined);
    if (latestVersion.get(key) !== version) {
      return; // a newer edit is already being validated
    }
    diagnostics.set(doc.uri, wire.map(toDiagnostic));
  } catch (err: any) {
    if (latestVersion.get(key) !== version) {
      return;
    }
    const message = `Pydantic YAML: ${err?.message ?? err}. See Output › Pydantic YAML.`;
    log(message);
    const diag = new vscode.Diagnostic(new vscode.Range(0, 0, 0, 1), message, vscode.DiagnosticSeverity.Error);
    diag.source = "pydantic";
    diag.code = "worker-error";
    diagnostics.set(doc.uri, [diag]);
  }
}

function scheduleValidation(doc: vscode.TextDocument) {
  const key = doc.uri.toString();
  const existing = debounceTimers.get(key);
  if (existing) {
    clearTimeout(existing);
  }
  const delay = config(doc.uri).get<number>("debounceMs") ?? 400;
  debounceTimers.set(
    key,
    setTimeout(() => {
      debounceTimers.delete(key);
      void validateDocument(doc);
    }, delay),
  );
}

function revalidateAll() {
  for (const doc of vscode.workspace.textDocuments) {
    if (isCandidate(doc)) {
      void validateDocument(doc);
    }
  }
  updateStatus();
}

// --------------------------------------------------------------------------- //
// Type highlighting (semantic tokens)
// --------------------------------------------------------------------------- //

/** Worker kind -> semantic token type declared in package.json `semanticTokenTypes`. */
const TOKEN_TYPE_OF: Record<TypeKind, string> = {
  string: "pydanticString",
  integer: "pydanticInteger",
  float: "pydanticFloat",
  boolean: "pydanticBoolean",
  null: "pydanticNull",
  enum: "pydanticEnum",
};
const TOKEN_TYPES = Object.values(TOKEN_TYPE_OF);
const semanticTokensChanged = new vscode.EventEmitter<void>();

async function provideTypeTokens(
  doc: vscode.TextDocument,
  cancel: vscode.CancellationToken,
): Promise<vscode.SemanticTokens> {
  const builder = new vscode.SemanticTokensBuilder();
  const cfg = config(doc.uri);
  const binding = isCandidate(doc) && cfg.get<boolean>("enable", true) && cfg.get<boolean>("typeHighlighting", true)
    ? resolveModel(doc)
    : undefined;
  if (!binding) {
    return builder.build();
  }
  const folder = folderFor(doc);
  try {
    const worker = await getWorker(folder);
    const tokens = await worker.types(doc.getText(), binding.model, config(folder).get<string>("yamlLoader") || undefined);
    if (!cancel.isCancellationRequested) {
      for (const [line, col, length, kind] of tokens) {
        const type = TOKEN_TYPES.indexOf(TOKEN_TYPE_OF[kind]);
        if (type >= 0) {
          builder.push(line, col, length, type, 0);
        }
      }
    }
  } catch (err: any) {
    log(`type highlighting failed: ${err?.message ?? err}`); // validation reports worker problems to the user
  }
  return builder.build();
}

// --------------------------------------------------------------------------- //
// Hover and go-to-definition
// --------------------------------------------------------------------------- //

async function infoAt(doc: vscode.TextDocument, pos: vscode.Position): Promise<WireInfo | null> {
  const binding = isCandidate(doc) && config(doc.uri).get<boolean>("enable", true) ? resolveModel(doc) : undefined;
  if (!binding) {
    return null;
  }
  const folder = folderFor(doc);
  try {
    const worker = await getWorker(folder);
    const loader = config(folder).get<string>("yamlLoader") || undefined;
    return await worker.info(doc.getText(), binding.model, pos.line, pos.character, loader);
  } catch (err: any) {
    log(`field lookup failed: ${err?.message ?? err}`);
    return null;
  }
}

const toRange = (r: WireInfo["range"]) => new vscode.Range(r.start[0], r.start[1], r.end[0], r.end[1]);

function hoverMarkdown(t: WireTarget): vscode.MarkdownString {
  const md = new vscode.MarkdownString();
  if (t.kind === "model") {
    md.appendCodeblock(`class ${t.name}`, "python");
  } else {
    md.appendCodeblock(`${t.owner}.${t.name}: ${t.type}`, "python");
    const facts: string[] = [];
    if (t.alias) {
      facts.push(`alias \`${t.alias}\``);
    }
    facts.push(t.required ? "required" : `default \`${t.default}\``);
    for (const c of t.constraints ?? []) {
      facts.push(`\`${c}\``);
    }
    md.appendMarkdown(facts.join(" · ") + "\n\n");
  }
  if (t.description) {
    md.appendText(t.description + "\n\n");
  }
  if (t.file && t.line !== null) {
    md.appendMarkdown(`*${vscode.workspace.asRelativePath(t.file)}:${t.line + 1}*`);
  }
  return md;
}

const hoverProvider: vscode.HoverProvider = {
  async provideHover(doc, pos) {
    const info = await infoAt(doc, pos);
    if (!info || !info.targets.length) {
      return undefined;
    }
    return new vscode.Hover(info.targets.map(hoverMarkdown), toRange(info.range));
  },
};

const definitionProvider: vscode.DefinitionProvider = {
  async provideDefinition(doc, pos) {
    const info = await infoAt(doc, pos);
    const links: vscode.LocationLink[] = [];
    for (const t of info?.targets ?? []) {
      if (!t.file || t.line === null) {
        continue;
      }
      const col = t.col ?? 0;
      const name = t.kind === "model" ? t.name.split(".").pop()! : t.name;
      links.push({
        originSelectionRange: toRange(info!.range),
        targetUri: vscode.Uri.file(t.file),
        targetRange: new vscode.Range(t.line, 0, t.line, Number.MAX_SAFE_INTEGER),
        targetSelectionRange: new vscode.Range(t.line, col, t.line, col + name.length),
      });
    }
    return links;
  },
};

// --------------------------------------------------------------------------- //
// Completion
// --------------------------------------------------------------------------- //

const completionProvider: vscode.CompletionItemProvider = {
  async provideCompletionItems(doc, pos, cancel) {
    const cfg = config(doc.uri);
    const binding =
      isCandidate(doc) && cfg.get<boolean>("enable", true) && cfg.get<boolean>("completion", true)
        ? resolveModel(doc)
        : undefined;
    if (!binding) {
      return undefined; // VS Code's own (word-based) suggestions apply
    }
    let result: WireCompletion | null = null;
    try {
      const worker = await getWorker(folderFor(doc));
      result = await worker.complete(doc.getText(), binding.model, pos.line, pos.character);
    } catch (err: any) {
      log(`completion failed: ${err?.message ?? err}`);
    }
    if (!result || cancel.isCancellationRequested) {
      return undefined;
    }
    const range = new vscode.Range(pos.line, result.start, pos.line, pos.character);
    return result.items.map((it) => {
      const item = new vscode.CompletionItem(
        it.kind === "field" ? { label: it.label, description: it.owner } : it.label,
        it.kind === "field" ? vscode.CompletionItemKind.Field : vscode.CompletionItemKind.EnumMember,
      );
      item.insertText = new vscode.SnippetString(it.insert);
      item.detail = it.detail;
      if (it.documentation) {
        item.documentation = new vscode.MarkdownString(it.documentation);
      }
      item.sortText = it.sort;
      item.range = range;
      return item;
    });
  },
};

// --------------------------------------------------------------------------- //
// Status bar
// --------------------------------------------------------------------------- //

function updateStatus() {
  const doc = vscode.window.activeTextEditor?.document;
  const binding = doc && isCandidate(doc) ? resolveModel(doc) : undefined;
  if (!binding) {
    statusItem.hide();
    return;
  }
  statusItem.text = `$(symbol-class) ${shortModelName(binding.model)}`;
  statusItem.tooltip = `Validated against ${binding.model} (from ${binding.source}). Click for the log.`;
  statusItem.show();
}

// --------------------------------------------------------------------------- //
// Activation
// --------------------------------------------------------------------------- //

export function activate(context: vscode.ExtensionContext) {
  output = vscode.window.createOutputChannel("Pydantic YAML");
  diagnostics = vscode.languages.createDiagnosticCollection("pydantic-yaml");
  statusItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusItem.command = "pydanticYaml.showOutput";
  workerScript = context.asAbsolutePath(path.join("python", "pydantic_yaml_worker.py"));

  context.subscriptions.push(output, diagnostics, statusItem, semanticTokensChanged);

  const yamlDocs: vscode.DocumentSelector = [
    { language: "yaml", scheme: "file" },
    { language: "yaml", scheme: "untitled" },
  ];
  context.subscriptions.push(
    vscode.languages.registerDocumentSemanticTokensProvider(
      yamlDocs,
      { onDidChangeSemanticTokens: semanticTokensChanged.event, provideDocumentSemanticTokens: provideTypeTokens },
      new vscode.SemanticTokensLegend(TOKEN_TYPES, []),
    ),
    vscode.languages.registerHoverProvider(yamlDocs, hoverProvider),
    vscode.languages.registerDefinitionProvider(yamlDocs, definitionProvider),
    vscode.languages.registerCompletionItemProvider(yamlDocs, completionProvider),
  );

  context.subscriptions.push(
    vscode.workspace.onDidOpenTextDocument((doc) => void validateDocument(doc)),
    vscode.workspace.onDidChangeTextDocument((e) => {
      if (isCandidate(e.document) && config(e.document.uri).get<string>("validateOn") !== "save") {
        scheduleValidation(e.document);
      }
    }),
    vscode.workspace.onDidSaveTextDocument((doc) => {
      if (isCandidate(doc)) {
        void validateDocument(doc);
      }
    }),
    vscode.workspace.onDidCloseTextDocument((doc) => {
      diagnostics.delete(doc.uri);
      latestVersion.delete(doc.uri.toString());
    }),
    vscode.window.onDidChangeActiveTextEditor(() => updateStatus()),
    vscode.workspace.onDidChangeConfiguration((e) => {
      if (e.affectsConfiguration(SECTION)) {
        restartWorkers("settings changed");
      }
    }),
    vscode.workspace.onDidChangeWorkspaceFolders(() => restartWorkers("workspace folders changed")),
  );

  // Model code changed -> the worker's imported modules are stale, so restart it.
  // pixi.toml / pixi.lock / pyproject.toml can change the activation environment too.
  const pyWatcher = vscode.workspace.createFileSystemWatcher("**/{*.py,pixi.toml,pixi.lock,pyproject.toml}");
  const onPy = (uri: vscode.Uri) => {
    if (config(uri).get<boolean>("restartOnPythonChange", true)) {
      scheduleRestart(`${vscode.workspace.asRelativePath(uri)} changed`);
    }
  };
  pyWatcher.onDidChange(onPy);
  pyWatcher.onDidCreate(onPy);
  pyWatcher.onDidDelete(onPy);
  context.subscriptions.push(pyWatcher);

  // Interpreter switched in the Python extension -> restart on the new one.
  const pyExt = vscode.extensions.getExtension("ms-python.python");
  if (pyExt) {
    Promise.resolve(pyExt.isActive ? pyExt.exports : pyExt.activate())
      .then((api: any) => {
        const evt = api?.environments?.onDidChangeActiveEnvironmentPath;
        if (evt) {
          context.subscriptions.push(evt(() => restartWorkers("Python interpreter changed")));
        }
      })
      .catch(() => undefined);
  }

  context.subscriptions.push(
    vscode.commands.registerCommand("pydanticYaml.restart", () => restartWorkers("restart command")),
    vscode.commands.registerCommand("pydanticYaml.validate", () => {
      const doc = vscode.window.activeTextEditor?.document;
      if (!doc) {
        return;
      }
      if (!resolveModel(doc)) {
        vscode.window.showInformationMessage(
          "No Pydantic model for this file. Add '# pydantic-model: package.module:ClassName' near the top, " +
            "or map a glob in the 'pydanticYaml.models' setting.",
        );
        return;
      }
      void validateDocument(doc);
    }),
    vscode.commands.registerCommand("pydanticYaml.showOutput", () => output.show(true)),
    { dispose: disposeWorkers },
  );

  revalidateAll();
}

export function deactivate() {
  disposeWorkers();
}
