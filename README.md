# Pydantic YAML Validator

Validate YAML files against Pydantic models **by running the models themselves**. Every `@field_validator`, `@model_validator`, discriminated union and `extra="forbid"` rule runs exactly as it does at runtime. JSON Schema tools (such as the Red Hat YAML extension) only check structure and types, so they miss rules written in Python.

This repository contains two tools that share one validation engine (`python/pydantic_yaml_worker.py`) and one way of declaring which model a file uses:

- **VS Code extension**: red underlines on the offending key or value while you type.
- **Command line** (`python/pydantic_yaml_check.py`): the same check locally or in CI, with GitHub annotations via `--format github`.

## Declaring which model a file uses

Both tools read the same declarations, so a repository configures this once.

**A comment in the file** (first 30 lines). This wins over everything else:

```yaml
# pydantic-model: mypkg.config:TrainConfig
run-name: baseline
epochs: 10
```

**Globs in `.vscode/settings.json`** (commit this file so CI sees it too):

```jsonc
{
  "pydanticYaml.models": {
    "mypkg.config:TrainConfig": ["configs/train/**/*.{yaml,yml}"],
    "mypkg.studies:Study": "studies/**/*.yaml"
  },
  "pydanticYaml.extraPaths": [],          // more sys.path entries, relative to the repo root
  "pydanticYaml.env": { "DATA_ROOT": "${workspaceFolder}/data" },
  "pydanticYaml.yamlLoader": "yaml:SafeLoader"
}
```

How the declarations behave:

- Keys are `package.module:ClassName`. A non-`BaseModel` target (a dataclass, `TypedDict` or `list[Thing]`) is validated with `TypeAdapter`.
- Globs are relative to the repository root and use VS Code syntax: `*` stays within one folder, `**` crosses folders, and `{yaml,yml}` matches either extension. `*.yaml` matches only files in the root folder.
- Entries are checked in the order written, and the first matching glob wins.
- YAML files with no comment and no matching glob are skipped, so CI files and k8s manifests are left alone.
- The repository root and its `src/` folder are always on `sys.path`.

## VS Code extension

**Install** from the [Visual Studio Marketplace](https://marketplace.visualstudio.com/items?itemName=your-publisher.pydantic-yaml-validator) (search for "Pydantic YAML Validator" in the Extensions view), or run `code --install-extension your-publisher.pydantic-yaml-validator`. Each `.vsix` is also attached to this repo's [Releases](https://github.com/your-org/pydantic-yaml-validator/releases) for **Extensions › … › Install from VSIX…**.

**Requirements:** `pydantic` and `PyYAML` installed in your project's environment, and a trusted workspace. The extension imports your code, so it is off in Restricted Mode.

**Which Python runs the validation**, in order:

1. `pydanticYaml.pythonPath`.
2. The interpreter selected in the Python extension.
3. `.pixi/envs/default` or `.venv` in the workspace.
4. `python3`.

**Environment variables:** the worker starts with VS Code's environment and adds two layers.

1. **pixi activation.** If the interpreter is in `.pixi/envs/<name>/`, the extension runs `pixi shell-hook --json --frozen` for that environment. That sets `[activation.env]` and activation scripts as `pixi run` would.
2. **`pydanticYaml.env`.** Values may use `${workspaceFolder}` and `${env:NAME}`, and `null` removes a variable.

The log (**Pydantic YAML: Show Log**) lists which variable names each layer set.

| Setting | Default | |
|---|---|---|
| `pydanticYaml.models` | `{}` | model → glob(s) |
| `pydanticYaml.pythonPath` | `""` | interpreter override (`${workspaceFolder}` expanded) |
| `pydanticYaml.env` | `{}` | extra environment variables |
| `pydanticYaml.activatePixi` | `true` | apply pixi activation for pixi interpreters |
| `pydanticYaml.pixiPath` | `""` | `pixi` executable (default: `PATH`, then `~/.pixi/bin`) |
| `pydanticYaml.extraPaths` | `[]` | extra `sys.path` entries |
| `pydanticYaml.yamlLoader` | `yaml:SafeLoader` | PyYAML loader class; use your own subclass for custom tags (`!include`) |
| `pydanticYaml.validateOn` | `change` | `change` (debounced) or `save` |
| `pydanticYaml.debounceMs` | `400` | |
| `pydanticYaml.restartOnPythonChange` | `true` | restart when `.py`, `pixi.toml`, `pixi.lock` or `pyproject.toml` changes |
| `pydanticYaml.timeoutMs` | `60000` | worker start and per-validation timeout |
| `pydanticYaml.typeHighlighting` | `true` | color values by the type their model field declares |
| `pydanticYaml.completion` | `true` | suggest model fields and allowed values |

**Type highlighting.** In a file bound to a model, each value is colored by the type its field *declares*, not by how YAML reads it. So `version: 1` on a `str` field is colored as a string, and `mode: fast` on a `Literal["fast", "slow"]` field is colored as an enum member. The types are read from the model's JSON schema, so aliases, nested models, `Optional`, `Union` (the member that fits the value wins), discriminated unions, `list`, `tuple` and `dict` are followed. Values of fields with no declared type (`Any`, unknown keys) keep the normal YAML colors.

| Token type | Field type | Falls back to the theme's color for |
|---|---|---|
| `pydanticString` | `str`, `Path`, `datetime`, ... | `string` |
| `pydanticInteger` | `int` | `constant.numeric.integer` |
| `pydanticFloat` | `float` | `constant.numeric.float` |
| `pydanticBoolean` | `bool` | `constant.language.boolean` |
| `pydanticNull` | `None` / `Optional` | `constant.language.null` |
| `pydanticEnum` | `Enum`, `Literal` | `variable.other.enummember` |

This uses semantic highlighting, which the built-in themes turn on. Many themes give integers and floats the same color; to tell them apart, or to choose your own colors, add rules for your theme to your settings ([VS Code docs](https://code.visualstudio.com/docs/configure/themes#_editor-semantic-highlighting)):

```jsonc
"editor.semanticTokenColorCustomizations": {
  "[Default Dark Modern]": {
    "enabled": true,
    "rules": {
      "pydanticInteger": "#b5cea8",
      "pydanticFloat": "#4ec9b0",
      "pydanticEnum": { "foreground": "#c586c0", "italic": true }
    }
  }
}
```

**Hover and go to definition.** In a file bound to a model:

- **Hover** over a key (or its value) to see the field's type hint, as `Optimizer.lr: float`, with its alias, whether it is required or its default, `Field` constraints such as `Ge(ge=0)`, its description, and the file and line that declare it.
- **Go to Definition** (F12, or Cmd/Ctrl+click) on a key opens the model's source at the line that declares the field, including fields inherited from a base model. On the `# pydantic-model:` comment it opens the model class.

Fields are found through nested models, `list` / `tuple` / `dict` items, `Optional` and unions. For a union of models, the member whose `Literal` fields match the YAML (a discriminator) is used, then the member that knows the most of the mapping's keys; if several are still equally good, hover shows all of them and Go to Definition offers each. Hover and Go to Definition need the file to parse as YAML, and Go to Definition needs the model's Python source on disk.

**Completion.** In a file bound to a model, suggestions come from the model instead of from words in the file:

- **Keys:** the fields of the mapping the cursor is in (by alias, required fields first, fields already present left out), with each field's type and description. Choosing one inserts `key: `, a pick list for `Literal`, `Enum` and `bool` fields, or an indented block for nested models, dicts and lists.
- **Values:** after `key: `, or on a new `- ` item, the values a `Literal`, `Enum` or `bool` field allows (and `null` for `Optional`).
- The cursor's place is worked out from indentation, so this works while the file is not yet valid YAML. Block style only: inside `{...}` / `[...]` there are no suggestions.
- For a union of models, the `Literal` tag (e.g. `kind: gp`) narrows the fields offered; without one, every member's fields are offered.
- Where there is nothing to suggest (unknown keys, `dict[str, ...]` keys, plain `str` values) VS Code's usual word suggestions still appear. Turn this off with `pydanticYaml.completion`.

Commands: **Pydantic YAML: Validate Current File**, **Restart Validator (reload models)**, **Show Log**. The status bar shows the model the open file is checked against.

## Command line

```bash
pixi run python path/to/pydantic_yaml_check.py                 # whole repo, from its root
python pydantic_yaml_check.py configs/train/run1.yaml           # specific files
python pydantic_yaml_check.py --model mypkg.config:TrainConfig='configs/**/*.yaml'
python pydantic_yaml_check.py --format json > report.json
```

Run it with the Python that has your models. It needs only `pydantic` and `PyYAML`, plus the worker module next to it (copy both files from [`python/`](python)). Use `--help` for all options.

- `--format github` prints each error as a GitHub Actions annotation on the exact line and column, and writes a table of every error to the job summary.
- Exit status: 0 when everything is valid, 1 for validation errors, 2 for configuration problems (unreadable settings, missing pydantic, or nothing bound when `--fail-on-empty` is set).
- `.git`, `node_modules`, `.pixi`, `.venv` and similar folders are always skipped.

## Where errors point

| Error | Location |
|---|---|
| bad value, `field_validator` | the value |
| missing field | the key of the mapping that is missing it (first line for top-level) |
| error on a list or mapping | its key, or the item itself for list items |
| `model_validator` (no field attached) | first line of the document |
| validator raising a non-`ValueError` (a bug in the validator) | first line; the message includes file:line |
| YAML syntax error, multiple documents | where the parser stopped |
| model cannot be imported | line 1 |

## Limitations

- One YAML document per file.
- Parsing uses PyYAML (YAML 1.1), the same as `yaml.safe_load`, so `yes` and `on` are booleans. If your runtime loads configs another way, set `yamlLoader` or expect small differences.
- Validation context (`model_validate(..., context=...)`) is not passed.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for building, testing and releasing.
