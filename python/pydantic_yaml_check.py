#!/usr/bin/env python3
"""Validate a repository's YAML files against their declared Pydantic models.

This is the CI counterpart of the Pydantic YAML VS Code extension and reads the
same declarations:

* a ``# pydantic-model: package.module:ClassName`` comment in the first 30 lines
  of a file (wins over everything else), then
* ``--model MODEL=GLOB`` arguments, then
* ``pydanticYaml.models`` in ``.vscode/settings.json`` (first matching glob wins).

``pydanticYaml.extraPaths``, ``pydanticYaml.yamlLoader`` and ``pydanticYaml.env``
from the same settings file are honoured too. Validation runs every field and
model validator, using the same code as the extension (pydantic_yaml_worker.py).

Run it with the Python environment your models live in (``pixi run python ...``,
``uv run python ...`` or an activated venv); it needs pydantic and PyYAML there.

Exit status: 0 all files valid, 1 validation errors, 2 configuration problems.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pydantic_yaml_worker as worker  # noqa: E402

MODELINE = re.compile(r"^\s*#\s*pydantic-model:\s*(\S+)")
MODELINE_SCAN_LINES = 30
DEFAULT_INCLUDE = ["**/*.yaml", "**/*.yml"]
DEFAULT_EXCLUDED_DIRS = {
    ".git", "node_modules", ".pixi", ".venv", "venv", "__pycache__",
    ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache",
}
MAX_SUMMARY_ROWS = 500


class ConfigError(Exception):
    """Problem with the configuration rather than with a YAML file (exit 2)."""


# --------------------------------------------------------------------------- #
# JSONC (VS Code settings allow comments and trailing commas)
# --------------------------------------------------------------------------- #

def parse_jsonc(text: str) -> dict:
    out = []
    i, n = 0, len(text)
    in_string = False
    while i < n:
        c = text[i]
        if in_string:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_string = False
            i += 1
        elif c == '"':
            in_string = True
            out.append(c)
            i += 1
        elif text.startswith("//", i):
            while i < n and text[i] not in "\r\n":
                i += 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            out.append(c)
            i += 1
    stripped = "".join(out)
    stripped = re.sub(r",(\s*[}\]])", r"\1", stripped)  # trailing commas
    return json.loads(stripped) if stripped.strip() else {}


# --------------------------------------------------------------------------- #
# Globs, with VS Code semantics: * and ? stay inside one path segment,
# ** spans segments, {a,b} alternates, [...] is a character class.
# --------------------------------------------------------------------------- #

def glob_to_regex(pattern: str) -> re.Pattern:
    pattern = pattern.replace("\\", "/").lstrip("/")
    out, i, depth = [], 0, 0
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if pattern.startswith("**", i):
                i += 2
                if pattern.startswith("/", i):
                    out.append("(?:.*/)?")
                    i += 1
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "{":
            out.append("(?:")
            depth += 1
        elif c == "}" and depth:
            out.append(")")
            depth -= 1
        elif c == "," and depth:
            out.append("|")
        elif c == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(re.escape(c))
            else:
                body = pattern[i + 1:end]
                if body[:1] in ("!", "^"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = end
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$")


@dataclass
class GlobSet:
    patterns: list[str]
    _compiled: list[re.Pattern] = field(init=False, repr=False)

    def __post_init__(self):
        self._compiled = [glob_to_regex(p) for p in self.patterns]

    def match(self, rel_posix: str) -> bool:
        return any(rx.match(rel_posix) for rx in self._compiled)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

@dataclass
class Config:
    root: Path
    bindings: list[tuple[str, GlobSet]]          # (model, globs), in priority order
    extra_paths: list[str]
    yaml_loader: str | None
    env: dict[str, str | None]
    include: GlobSet
    exclude: GlobSet


def expand_vars(value: str, root: Path, env: dict) -> str:
    value = value.replace("${workspaceFolder}", str(root))
    return re.sub(r"\$\{env:([^}]+)\}", lambda m: env.get(m.group(1), ""), value)


def load_config(args) -> Config:
    root = Path(args.root).resolve()
    if not root.is_dir():
        raise ConfigError(f"--root {args.root} is not a directory")

    settings: dict = {}
    settings_path = Path(args.settings) if args.settings else root / ".vscode" / "settings.json"
    if not settings_path.is_absolute():
        settings_path = (Path.cwd() / settings_path).resolve()
    if settings_path.is_file():
        try:
            settings = parse_jsonc(settings_path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise ConfigError(f"could not read {settings_path}: {exc}") from exc
    elif args.settings:
        raise ConfigError(f"settings file {args.settings} not found")

    def setting(key, default):
        return settings.get(f"pydanticYaml.{key}", default)

    bindings: list[tuple[str, GlobSet]] = []
    for item in args.model or []:
        model, sep, glob = item.partition("=")
        if not sep or not model.strip() or not glob.strip():
            raise ConfigError(f"--model expects MODEL=GLOB, got {item!r}")
        bindings.append((model.strip(), GlobSet([glob.strip()])))
    models = setting("models", {})
    if not isinstance(models, dict):
        raise ConfigError("pydanticYaml.models must be an object of model -> glob(s)")
    for model, globs in models.items():
        globs = [globs] if isinstance(globs, str) else list(globs)
        bindings.append((model, GlobSet(globs)))

    extra = [str(root)]
    if (root / "src").is_dir():
        extra.append(str(root / "src"))
    for p in setting("extraPaths", []):
        extra.append(str(Path(p) if os.path.isabs(p) else root / p))

    return Config(
        root=root,
        bindings=bindings,
        extra_paths=extra,
        yaml_loader=setting("yamlLoader", None) or None,
        env={} if args.ignore_settings_env else dict(setting("env", {}) or {}),
        include=GlobSet(args.include or DEFAULT_INCLUDE),
        exclude=GlobSet(args.exclude or []),
    )


def apply_env(cfg: Config) -> list[str]:
    for name, value in cfg.env.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = expand_vars(str(value), cfg.root, os.environ)
    return list(cfg.env)


# --------------------------------------------------------------------------- #
# Finding files and their models
# --------------------------------------------------------------------------- #

def modeline_model(text: str) -> str | None:
    for line in text.splitlines()[:MODELINE_SCAN_LINES]:
        m = MODELINE.match(line)
        if m:
            return m.group(1)
    return None


def walk(root: Path, exclude: GlobSet):
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir + "/"
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in DEFAULT_EXCLUDED_DIRS and not exclude.match(rel_dir + d)
        )
        for name in sorted(filenames):
            rel = rel_dir + name
            if not exclude.match(rel):
                yield root / rel, rel


def explicit_files(paths: list[str], cfg: Config):
    for raw in paths:
        p = Path(raw).resolve()
        if p.is_dir():
            yield from ((f, r) for f, r in walk(cfg.root, cfg.exclude) if p in f.parents)
            continue
        try:
            rel = p.relative_to(cfg.root).as_posix()
        except ValueError:
            raise ConfigError(f"{raw} is outside --root {cfg.root}")
        if p.is_file() and not cfg.exclude.match(rel):
            yield p, rel


@dataclass
class Target:
    path: Path
    rel: str
    model: str
    source: str
    text: str


def find_targets(cfg: Config, paths: list[str]) -> tuple[list[Target], int]:
    """Returns the files to validate and how many YAML files had no model."""
    candidates = explicit_files(paths, cfg) if paths else walk(cfg.root, cfg.exclude)
    targets, unbound = [], 0
    for path, rel in candidates:
        by_glob = next(((m, g) for m, g in cfg.bindings if g.match(rel)), None)
        is_yaml = cfg.include.match(rel)
        if not by_glob and not is_yaml:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"could not read {rel}: {exc}") from exc
        model = modeline_model(text)
        if model:
            targets.append(Target(path, rel, model, "modeline", text))
        elif by_glob:
            targets.append(Target(path, rel, by_glob[0], f"glob {by_glob[1].patterns[0]!r}", text))
        else:
            unbound += 1
    return targets, unbound


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #

def _esc_data(s: str) -> str:
    return s.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _esc_prop(s: str) -> str:
    return _esc_data(s).replace(":", "%3A").replace(",", "%2C")


def github_annotation(display_path: str, d: dict) -> str:
    (sl, sc), (el, ec) = d["range"]["start"], d["range"]["end"]
    level = "warning" if d.get("severity") == "warning" else "error"
    props = [f"file={_esc_prop(display_path)}", f"line={sl + 1}", f"col={sc + 1}"]
    if el == sl:  # GitHub only honours endColumn on single-line ranges; it is the last column, inclusive
        props += [f"endLine={el + 1}", f"endColumn={max(ec, sc + 1)}"]
    else:
        props.append(f"endLine={el + 1}")
    props.append(f"title={_esc_prop('pydantic ' + d['code'])}")
    return f"::{level} {','.join(props)}::{_esc_data(d['message'])}"


def text_line(display_path: str, d: dict) -> str:
    (sl, sc) = d["range"]["start"]
    return f"{display_path}:{sl + 1}:{sc + 1}: {d['code']}: {d['message']}"


def write_summary(results, files_checked: int, unbound: int, path: str) -> None:
    errors = [(p, d) for p, diags in results for d in diags]
    lines = ["## Pydantic YAML validation", ""]
    if errors:
        bad_files = sum(1 for _, diags in results if diags)
        lines.append(f"**{len(errors)} error(s)** in {bad_files} of {files_checked} file(s).")
    else:
        lines.append(f"All {files_checked} file(s) valid.")
    if unbound:
        lines.append(f"\n{unbound} YAML file(s) have no declared model and were skipped.")
    if errors:
        lines += ["", "| File | Line | Error | Message |", "|---|---|---|---|"]
        for p, d in errors[:MAX_SUMMARY_ROWS]:
            msg = d["message"].replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{p}` | {d['range']['start'][0] + 1} | `{d['code']}` | {msg} |")
        if len(errors) > MAX_SUMMARY_ROWS:
            lines.append(f"\n…and {len(errors) - MAX_SUMMARY_ROWS} more; see the job log.")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def write_outputs(path: str, **values) -> None:
    with open(path, "a", encoding="utf-8") as f:
        for k, v in values.items():
            f.write(f"{k}={v}\n")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Validate YAML files against their declared Pydantic models.",
        epilog="Exit status: 0 valid, 1 validation errors, 2 configuration problems.",
    )
    p.add_argument("paths", nargs="*", help="only check these files or folders (default: the whole --root)")
    p.add_argument("--root", default=".", help="repository root; globs are relative to it (default: .)")
    p.add_argument("--settings", help="settings file with pydanticYaml.* keys (default: ROOT/.vscode/settings.json)")
    p.add_argument("--model", action="append", metavar="MODEL=GLOB",
                   help="bind files to a model, e.g. mypkg.config:TrainConfig=configs/**/*.yaml; "
                        "checked before pydanticYaml.models (repeatable)")
    p.add_argument("--include", action="append", metavar="GLOB",
                   help=f"files scanned for '# pydantic-model:' comments (default: {' '.join(DEFAULT_INCLUDE)})")
    p.add_argument("--exclude", action="append", metavar="GLOB", help="files or folders to skip (repeatable)")
    p.add_argument("--format", choices=["auto", "text", "github", "json"], default="auto",
                   help="auto = github under GitHub Actions, otherwise text")
    p.add_argument("--fail-on-empty", action="store_true", help="exit 2 if no file is bound to a model")
    p.add_argument("--ignore-settings-env", action="store_true", help="do not apply pydanticYaml.env")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    fmt = args.format
    if fmt == "auto":
        fmt = "github" if os.environ.get("GITHUB_ACTIONS") == "true" else "text"

    out = sys.stdout
    sys.stdout = sys.stderr  # anything the user's models print goes to stderr

    def emit(line: str = "") -> None:
        out.write(line + "\n")
        out.flush()

    try:
        if worker.pydantic is None or worker.yaml is None:
            missing = [n for n, m in (("pydantic", worker.pydantic), ("PyYAML", worker.yaml)) if m is None]
            raise ConfigError(f"{' and '.join(missing)} not installed in {sys.executable}")
        cfg = load_config(args)
        for p in reversed(cfg.extra_paths):
            if p not in sys.path:
                sys.path.insert(0, p)
        env_names = apply_env(cfg)
        targets, unbound = find_targets(cfg, args.paths)
    except ConfigError as exc:
        if fmt == "github":
            emit(f"::error title=pydantic-yaml configuration::{_esc_data(str(exc))}")
        else:
            print(f"pydantic-yaml-check: {exc}", file=sys.stderr)
        return 2

    if fmt != "json":
        print(f"python {sys.executable}, pydantic {worker.pydantic.VERSION}, PyYAML {worker.yaml.__version__}",
              file=sys.stderr)
        if env_names:
            print(f"pydanticYaml.env set: {', '.join(env_names)}", file=sys.stderr)

    workspace = Path(os.environ.get("GITHUB_WORKSPACE") or Path.cwd()).resolve()

    def display(t: Target) -> str:
        try:
            return t.path.relative_to(workspace).as_posix()
        except ValueError:
            return t.rel

    results: list[tuple[str, list[dict]]] = []
    for t in targets:
        diags = worker.validate(t.text, t.model, cfg.yaml_loader)
        results.append((display(t), diags))
        if fmt in ("text", "github"):
            status = f"{len(diags)} error(s)" if diags else "ok"
            print(f"{display(t)}: {t.model} ({t.source}): {status}", file=sys.stderr)
        if fmt == "github":
            for d in diags:
                emit(text_line(display(t), d))
                emit(github_annotation(display(t), d))
        elif fmt == "text":
            for d in diags:
                emit(text_line(display(t), d))

    error_count = sum(len(d) for _, d in results)
    files_with_errors = sum(1 for _, d in results if d)

    if fmt == "json":
        emit(json.dumps({
            "files_checked": len(targets),
            "files_with_errors": files_with_errors,
            "error_count": error_count,
            "unbound_yaml_files": unbound,
            "files": [{"path": p, "diagnostics": d} for p, d in results],
        }, indent=2))
    else:
        print(f"\n{len(targets)} file(s) checked, {error_count} error(s) in {files_with_errors} file(s), "
              f"{unbound} YAML file(s) without a model.", file=sys.stderr)

    if fmt == "github":
        if error_count > 10:
            emit(f"::notice title=pydantic-yaml::{error_count} errors found; GitHub shows at most 10 "
                 "annotations per step. The full list is in the job log and the job summary.")
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            write_summary(results, len(targets), unbound, os.environ["GITHUB_STEP_SUMMARY"])
    if os.environ.get("GITHUB_OUTPUT"):
        write_outputs(os.environ["GITHUB_OUTPUT"], **{
            "files-checked": len(targets), "error-count": error_count,
            "files-with-errors": files_with_errors,
        })

    if not targets:
        msg = "no YAML files are bound to a model (no '# pydantic-model:' comments or matching pydanticYaml.models globs)"
        if args.fail_on_empty:
            if fmt == "github":
                emit(f"::error title=pydantic-yaml::{msg}")
            else:
                print(f"pydantic-yaml-check: {msg}", file=sys.stderr)
            return 2
        if fmt == "github":
            emit(f"::warning title=pydantic-yaml::{msg}")
    return 1 if error_count else 0


if __name__ == "__main__":
    sys.exit(main())
