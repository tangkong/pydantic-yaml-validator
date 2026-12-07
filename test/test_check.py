"""Run: python -I test/test_check.py  (from the repo root)."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
CHECK = ROOT / "python" / "pydantic_yaml_check.py"
REPO = ROOT / "test" / "fixtures" / "repo"
sys.path.insert(0, str(ROOT / "python"))
import pydantic_yaml_check as chk  # noqa: E402


def ok(name):
    print("ok", name)


# ---- globs, with VS Code semantics ----------------------------------------
cases = [
    ("*.yaml", "a.yaml", True), ("*.yaml", "dir/a.yaml", False),
    ("**/*.yaml", "a.yaml", True), ("**/*.yaml", "x/y/a.yaml", True),
    ("configs/**/*.yaml", "configs/a.yaml", True), ("configs/**/*.yaml", "configs/x/y/a.yaml", True),
    ("configs/**/*.yaml", "other/configs/a.yaml", False),
    ("configs/**", "configs/x/y.txt", True),
    ("**/*.{yaml,yml}", "a/b.yml", True), ("**/*.{yaml,yml}", "a/b.json", False),
    ("/configs/*.yaml", "configs/a.yaml", True),
    ("c?nfig.yaml", "config.yaml", True), ("c?nfig.yaml", "c/nfig.yaml", False),
    ("run[0-9].yaml", "run3.yaml", True), ("run[!0-9].yaml", "runx.yaml", True), ("run[!0-9].yaml", "run3.yaml", False),
    ("a.b.yaml", "aXb.yaml", False),  # dots are literal
    ("**", "anything/at/all", True),
]
for pat, path, want in cases:
    got = bool(chk.glob_to_regex(pat).match(path))
    assert got == want, f"glob {pat!r} vs {path!r}: got {got}, want {want}"
ok(f"globs ({len(cases)} cases)")

# ---- JSONC ------------------------------------------------------------------
j = chk.parse_jsonc('// c\n{"u": "http://x//y", /* b */ "s": "a\\"//b", "l": [1, 2,], }')
assert j == {"u": "http://x//y", "s": 'a"//b', "l": [1, 2]}, j
assert chk.parse_jsonc("") == {}
ok("JSONC: comments, trailing commas, // and escaped quotes inside strings")

# ---- annotation escaping ----------------------------------------------------
a = chk.github_annotation("dir/a,b.yaml", {
    "message": "50% bad\nnext", "code": "x", "severity": "error",
    "range": {"start": [2, 4], "end": [2, 9]}})
assert a == "::error file=dir/a%2Cb.yaml,line=3,col=5,endLine=3,endColumn=9,title=pydantic x::50%25 bad%0Anext", a
ok("GitHub annotation format and escaping")


# ---- end to end (subprocess: the checker sets env vars) ----------------------
def run(*args, env_extra=None, cwd=REPO):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_") and k != "DATA_ROOT"}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-I", str(CHECK), *args], cwd=cwd, env=env,
                          capture_output=True, text=True)


r = run("--format", "json")
assert r.returncode == 1, (r.returncode, r.stderr)
res = json.loads(r.stdout)
by_path = {f["path"]: f["diagnostics"] for f in res["files"]}
assert set(by_path) == {"configs/train/good.yaml", "configs/train/nested/bad.yml", "studies/jitter.yaml"}, by_path
assert by_path["configs/train/good.yaml"] == []
assert by_path["studies/jitter.yaml"] == [], "pydanticYaml.env (${workspaceFolder}) should make $DATA_ROOT resolve"
codes = sorted(d["code"] for d in by_path["configs/train/nested/bad.yml"])
assert codes == ["assertion_error", "int_parsing", "value_error"], codes
assert res["unbound_yaml_files"] == 2  # deploy/k8s.yaml, data/.../jitter_pattern.yaml
ok("discovery: settings globs (braces, **), modeline, .pixi/node_modules skipped, unbound counted")
ok("settings: JSONC, extraPaths, env with ${workspaceFolder}")
ok("validation errors -> exit 1")

r = run("--format", "json", "--ignore-settings-env")
diags = {f["path"]: f["diagnostics"] for f in json.loads(r.stdout)["files"]}["studies/jitter.yaml"]
assert diags and diags[0]["code"] == "validator-exception" and "$DATA_ROOT" in diags[0]["message"]
ok("--ignore-settings-env reproduces the unset-$DATA_ROOT failure")

r = run("--format", "json", "configs/train/good.yaml", "studies")
assert r.returncode == 0, r.stderr
assert sorted(f["path"] for f in json.loads(r.stdout)["files"]) == ["configs/train/good.yaml", "studies/jitter.yaml"]
ok("explicit file and folder arguments restrict the check; all valid -> exit 0")

r = run("--format", "json", "--exclude", "configs/train/nested/**")
assert r.returncode == 0 and "configs/train/nested/bad.yml" not in r.stdout
ok("--exclude")

r = run("--format", "json", "--model", "mypkg.config:TrainConfig=deploy/*.yaml", "deploy")
f = json.loads(r.stdout)["files"]
assert [x["path"] for x in f] == ["deploy/k8s.yaml"] and any(d["code"] == "missing" for d in f[0]["diagnostics"])
ok("--model MODEL=GLOB binds extra files")

r = run("--format", "text")
assert r.returncode == 1
assert "configs/train/nested/bad.yml:2:9: int_parsing: epochs:" in r.stdout, r.stdout
ok("text format: path:line:col: code: message")

with tempfile.TemporaryDirectory() as td:
    summary, output = pathlib.Path(td, "summary.md"), pathlib.Path(td, "output")
    r = run(env_extra={"GITHUB_ACTIONS": "true", "GITHUB_WORKSPACE": str(REPO.parent),
                       "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(output)})
    assert r.returncode == 1
    ann = [l for l in r.stdout.splitlines() if l.startswith("::error ")]
    assert len(ann) == 3 and all("file=repo/configs/train/nested/bad.yml" in l for l in ann), ann
    assert "line=2,col=9,endLine=2,endColumn=11,title=pydantic int_parsing::" in r.stdout
    s = summary.read_text()
    assert "**3 error(s)** in 1 of 3 file(s)" in s and "| `repo/configs/train/nested/bad.yml` | 2 | `int_parsing` |" in s, s
    assert output.read_text().splitlines() == ["files-checked=3", "error-count=3", "files-with-errors=1"]
ok("github format: annotations relative to GITHUB_WORKSPACE, job summary, step outputs")

with tempfile.TemporaryDirectory() as td:
    r = run("--format", "json", "--root", td)
    assert r.returncode == 0 and json.loads(r.stdout)["files_checked"] == 0
    r = run("--fail-on-empty", "--root", td)
    assert r.returncode == 2 and "no YAML files are bound" in r.stderr
ok("no bound files: warning by default, exit 2 with --fail-on-empty")

with tempfile.TemporaryDirectory() as td:
    pathlib.Path(td, ".vscode").mkdir()
    pathlib.Path(td, ".vscode", "settings.json").write_text('{"pydanticYaml.models": {"a:B": "x"')
    r = run("--root", td)
    assert r.returncode == 2 and "could not read" in r.stderr, r.stderr
    r = run("--root", td, "--settings", "/nope.json")
    assert r.returncode == 2
    r = run("--model", "nonsense")
    assert r.returncode == 2 and "MODEL=GLOB" in r.stderr
ok("configuration problems -> exit 2")

with tempfile.TemporaryDirectory() as td:
    pathlib.Path(td, "a.yaml").write_text("# pydantic-model: mypkg.nasty:Noisy\nx: 1\n")
    pathlib.Path(td, "s.json").write_text(json.dumps({"pydanticYaml.extraPaths": [str(REPO.parent)]}))
    r = run("--format", "json", "--root", td, "--settings", str(pathlib.Path(td, "s.json")))
    assert r.returncode == 0, r.stderr
    json.loads(r.stdout)  # a print() in a validator must not corrupt JSON output
    assert "debug print from user code" in r.stderr
ok("user print() goes to stderr, JSON output stays valid")

print("\nALL PASSED")
