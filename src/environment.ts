// Builds the worker's environment variables. No `vscode` import, so it can be tested under plain Node.
import { execFile } from "child_process";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";

/** If `python` lives in `<project>/.pixi/envs/<name>/...`, returns the project root and env name. */
export function pixiEnvOf(python: string): { projectRoot: string; envName: string } | undefined {
  const m = /^(.*?)[\\/]\.pixi[\\/]envs[\\/]([^\\/]+)[\\/]/.exec(python);
  return m ? { projectRoot: m[1], envName: m[2] } : undefined;
}

/** Finds the pixi executable: explicit setting, then PATH, then the default install location. */
export function findPixi(configured: string | undefined, env: NodeJS.ProcessEnv): string | undefined {
  if (configured) {
    return configured;
  }
  const exe = process.platform === "win32" ? "pixi.exe" : "pixi";
  for (const dir of (env.PATH ?? "").split(path.delimiter)) {
    if (dir && fs.existsSync(path.join(dir, exe))) {
      return path.join(dir, exe);
    }
  }
  const home = env.PIXI_HOME ?? path.join(os.homedir(), ".pixi");
  const fallback = path.join(home, "bin", exe);
  return fs.existsSync(fallback) ? fallback : undefined;
}

/**
 * Runs `pixi shell-hook --json` and returns the variables pixi's activation sets
 * ([activation.env], activation scripts, CONDA_PREFIX, PATH, ...).
 * `--frozen` keeps pixi from rewriting pixi.lock on the user's behalf.
 */
export function pixiActivationEnv(
  pixi: string,
  projectRoot: string,
  envName: string,
  baseEnv: NodeJS.ProcessEnv,
  timeoutMs: number,
): Promise<Record<string, string>> {
  const args = ["shell-hook", "--json", "--frozen", "--manifest-path", projectRoot, "--environment", envName];
  return new Promise((resolve, reject) => {
    execFile(
      pixi,
      args,
      { cwd: projectRoot, env: baseEnv, timeout: timeoutMs, maxBuffer: 16 * 1024 * 1024 },
      (err, stdout, stderr) => {
        if (err) {
          reject(new Error(`'${pixi} ${args.join(" ")}' failed: ${stderr.trim() || err.message}`));
          return;
        }
        try {
          const vars = JSON.parse(stdout).environment_variables;
          if (!vars || typeof vars !== "object") {
            throw new Error("no environment_variables key");
          }
          resolve(vars);
        } catch (e: any) {
          reject(new Error(`could not parse pixi shell-hook output: ${e.message}`));
        }
      },
    );
  });
}

/** Expands `${workspaceFolder}` and `${env:NAME}` (NAME looked up in `env`; unset -> empty). */
export function expandVars(value: string, workspaceFolder: string, env: NodeJS.ProcessEnv): string {
  return value
    .replace(/\$\{workspaceFolder\}/g, workspaceFolder)
    .replace(/\$\{env:([^}]+)\}/g, (_, name: string) => env[name] ?? "");
}

/** Applies the user's `pydanticYaml.env` setting on top of `env`, in order. */
export function applyUserEnv(
  env: NodeJS.ProcessEnv,
  userEnv: Record<string, string | null> | undefined,
  workspaceFolder: string,
): NodeJS.ProcessEnv {
  const out = { ...env };
  for (const [name, value] of Object.entries(userEnv ?? {})) {
    if (value === null) {
      delete out[name];
    } else {
      out[name] = expandVars(String(value), workspaceFolder, out);
    }
  }
  return out;
}
