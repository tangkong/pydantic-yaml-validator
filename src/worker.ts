// Client for the Python worker. No `vscode` import, so it can be tested under plain Node.
import { ChildProcess, spawn } from "child_process";
import * as readline from "readline";

export interface WireDiagnostic {
  message: string;
  code: string;
  severity: "error" | "warning";
  range: { start: [number, number]; end: [number, number] };
}

/** Kinds the worker reports (TYPE_KINDS in pydantic_yaml_worker.py). */
export type TypeKind = "string" | "integer" | "float" | "boolean" | "null" | "enum";
export type WireTypeToken = [number, number, number, TypeKind];

/** A model field (or, on the modeline, the model class) found at a position. */
export interface WireTarget {
  kind: "field" | "model";
  owner: string | null;
  name: string;
  alias?: string | null;
  type: string;
  required?: boolean;
  default?: string | null;
  description?: string | null;
  constraints?: string[];
  /** Where it is declared, 0-based; null when Python has no source for it. */
  file: string | null;
  line: number | null;
  col: number | null;
  source?: string | null;
}

export interface WireInfo {
  range: { start: [number, number]; end: [number, number] };
  targets: WireTarget[];
}

export interface WireCompletionItem {
  label: string;
  kind: "field" | "value";
  detail: string;
  owner?: string;
  documentation?: string;
  /** Snippet text (VS Code snippet syntax). */
  insert: string;
  sort: string;
}

export interface WireCompletion {
  /** Column where the word being typed starts; it is replaced up to the cursor. */
  start: number;
  items: WireCompletionItem[];
}

export interface ReadyInfo {
  python: string;
  pydantic: string | null;
  pyyaml: string | null;
}

export interface WorkerOptions {
  python: string;
  script: string;
  extraPaths: string[];
  cwd: string;
  timeoutMs: number;
  /** Full environment for the worker; defaults to this process's environment. */
  env?: NodeJS.ProcessEnv;
  log: (line: string) => void;
}

interface Pending {
  resolve: (value: any) => void;
  reject: (err: Error) => void;
  timer: NodeJS.Timeout;
}

export class WorkerClient {
  private proc?: ChildProcess;
  private ready?: Promise<ReadyInfo>;
  private pending = new Map<number, Pending>();
  private nextId = 1;

  constructor(private readonly opts: WorkerOptions) {}

  /** Starts the worker if needed; resolves once it reports ready. */
  start(): Promise<ReadyInfo> {
    if (this.ready) {
      return this.ready;
    }
    const { python, script, extraPaths, cwd, log } = this.opts;
    log(`starting worker: ${python} ${script}`);
    const proc = spawn(python, ["-u", script, ...extraPaths], {
      cwd,
      stdio: ["pipe", "pipe", "pipe"],
      env: { ...(this.opts.env ?? process.env), PYTHONUNBUFFERED: "1" },
    });
    this.proc = proc;

    this.ready = new Promise<ReadyInfo>((resolve, reject) => {
      const startTimer = setTimeout(() => {
        reject(new Error(`worker did not start within ${this.opts.timeoutMs} ms`));
        this.kill();
      }, this.opts.timeoutMs);

      proc.on("error", (err) => {
        clearTimeout(startTimer);
        reject(new Error(`could not run '${python}': ${err.message}`));
        this.handleExit(`spawn error: ${err.message}`);
      });

      const rl = readline.createInterface({ input: proc.stdout! });
      rl.on("line", (line) => {
        let msg: any;
        try {
          msg = JSON.parse(line);
        } catch {
          log(`[worker stdout] ${line}`);
          return;
        }
        if (msg.type === "ready") {
          clearTimeout(startTimer);
          log(`worker ready: python=${msg.python} pydantic=${msg.pydantic} pyyaml=${msg.pyyaml}`);
          resolve(msg as ReadyInfo);
          return;
        }
        const p = this.pending.get(msg.id);
        if (!p) {
          return;
        }
        this.pending.delete(msg.id);
        clearTimeout(p.timer);
        if (msg.error) {
          p.reject(new Error(msg.error));
        } else {
          p.resolve(msg);
        }
      });
    });
    // Avoid unhandled-rejection noise; callers observe the rejection through start().
    this.ready.catch(() => undefined);

    proc.stderr!.on("data", (chunk: Buffer) => {
      for (const line of chunk.toString().split(/\r?\n/)) {
        if (line.trim()) {
          log(`[worker] ${line}`);
        }
      }
    });
    proc.on("exit", (code, signal) => {
      if (this.proc === proc) {
        this.handleExit(`exited (code=${code}, signal=${signal})`);
      }
    });
    return this.ready;
  }

  async validate(text: string, model: string, loader?: string): Promise<WireDiagnostic[]> {
    const res = await this.request({ op: "validate", text, model, loader });
    return res.diagnostics as WireDiagnostic[];
  }

  /** Declared type of each scalar value: [line, col, length, kind], 0-based. */
  async types(text: string, model: string, loader?: string): Promise<WireTypeToken[]> {
    const res = await this.request({ op: "types", text, model, loader });
    return res.tokens as WireTypeToken[];
  }

  /** The model field at a 0-based position, for hover and go-to-definition. */
  async info(text: string, model: string, line: number, col: number, loader?: string): Promise<WireInfo | null> {
    const res = await this.request({ op: "info", text, model, loader, line, col });
    return (res.info ?? null) as WireInfo | null;
  }

  /** Field names, or a field's allowed values, at a 0-based position. */
  async complete(text: string, model: string, line: number, col: number): Promise<WireCompletion | null> {
    const res = await this.request({ op: "complete", text, model, line, col });
    return (res.completion ?? null) as WireCompletion | null;
  }

  private async request(body: object): Promise<any> {
    await this.start();
    const proc = this.proc;
    if (!proc || !proc.stdin || proc.exitCode !== null) {
      throw new Error("worker is not running");
    }
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`validation timed out after ${this.opts.timeoutMs} ms; worker restarted`));
        this.kill();
      }, this.opts.timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      proc.stdin!.write(JSON.stringify({ id, ...body }) + "\n");
    });
  }

  private handleExit(reason: string) {
    this.opts.log(`worker ${reason}`);
    for (const [, p] of this.pending) {
      clearTimeout(p.timer);
      p.reject(new Error(`worker ${reason}`));
    }
    this.pending.clear();
    this.proc = undefined;
    this.ready = undefined; // next request starts a fresh worker
  }

  private kill() {
    const proc = this.proc;
    if (proc) {
      this.handleExit("stopped");
      proc.kill();
    }
  }

  dispose() {
    this.kill();
  }
}
