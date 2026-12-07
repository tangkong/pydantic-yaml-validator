// Pure helpers (no `vscode` import) for working out which model a file uses.

const MODELINE = /^\s*#\s*pydantic-model:\s*(\S+)/;
const MODELINE_SCAN_LINES = 30;

/** Returns the model spec from a `# pydantic-model: pkg.mod:Class` comment, if present. */
export function modelFromModeline(text: string): string | undefined {
  const lines = text.split(/\r?\n/, MODELINE_SCAN_LINES);
  for (const line of lines) {
    const m = MODELINE.exec(line);
    if (m) {
      return m[1];
    }
  }
  return undefined;
}

/** Normalises the `pydanticYaml.models` setting into [model, globs[]] pairs. */
export function modelGlobPairs(setting: Record<string, string | string[]> | undefined): [string, string[]][] {
  if (!setting) {
    return [];
  }
  return Object.entries(setting).map(([model, globs]) => [model, Array.isArray(globs) ? globs : [globs]]);
}

/** Short display name for the status bar: 'pkg.mod:TrainConfig' -> 'TrainConfig'. */
export function shortModelName(spec: string): string {
  const tail = spec.includes(":") ? spec.split(":").pop()! : spec.split(".").pop()!;
  return tail || spec;
}
