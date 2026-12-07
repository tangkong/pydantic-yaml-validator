"""Run: python -I test/test_worker.py  (from the repo root)."""
import pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "python"), str(ROOT / "test" / "fixtures")]
import pydantic_yaml_worker as w  # noqa: E402

M = "mypkg.config:TrainConfig"
BASE = """run-name: a
epochs: 3
batch_size: 64
optimizer:
  name: adam
  lr: 0.001
surrogate:
  kind: mlp
  hidden: [64, 128]
inputs: [x]
"""

def run(text, model=M, loader=None):
    out = []
    lines = text.splitlines()
    for d in w.validate(text, model, loader):
        (sl, sc), (el, ec) = d["range"]["start"], d["range"]["end"]
        out.append((d["code"], sl, lines[sl][sc:ec] if sl < len(lines) else ""))
    return out

def check(name, got, want):
    assert got == want, f"{name}\n got:  {got}\n want: {want}"
    print("ok", name)

check("valid", run(BASE), [])
check("field_validator", run(BASE.replace("lr: 0.001", "lr: 0")), [("value_error", 5, "0")])
check("type error", run(BASE.replace("epochs: 3", "epochs: lots")), [("int_parsing", 1, "lots")])
check("extra forbid", run(BASE.replace("  lr: 0.001", "  lr: 0.001\n  betas: 1")), [("extra_forbidden", 6, "1")])
check("assert in validator, through discriminated union",
      run(BASE.replace("[64, 128]", "[64, 100]")), [("assertion_error", 8, "hidden")])
check("missing nested field -> parent key",
      run(BASE.replace("  lr: 0.001\n", "")), [("missing", 3, "optimizer")])
check("missing top-level field", run(BASE.replace("inputs: [x]\n", "")), [("missing", 0, "run-name: a")])
check("model_validator", run(BASE.replace("batch_size: 64", "batch_size: 9999")), [("value_error", 0, "run-name: a")])
check("bad discriminator tag", run(BASE.replace("kind: mlp", "kind: rnn")), [("union_tag_invalid", 6, "surrogate")])
check("list index", run(BASE.replace("inputs: [x]", "inputs: [x, {a: 1}]")), [("string_type", 9, "{a: 1}")])
check("validator raising TypeError", run(BASE.replace("run-name: a", "run-name: boom"))[0][:2], ("validator-exception", 0))
check("yaml syntax", run(BASE.replace("[64, 128]", "[64, 128"))[0][:2], ("yaml-syntax", 9))
check("multi-document file is a YAML error", run(BASE + "---\na: 1\n")[0][0], "yaml-syntax")
check("model import error", run(BASE, model="mypkg.nope:X")[0][0], "model-import-error")
check("bad attribute", run(BASE, model="mypkg.config:Nope")[0][0], "model-import-error")
custom = BASE.replace("epochs: 3", "epochs: !env FROM_ENV")
check("custom tag with SafeLoader fails", run(custom)[0][0], "yaml-syntax")
check("custom tag with custom loader", run(custom, loader="mypkg.loaders:EnvLoader"), [])
check("TypeAdapter target (non-BaseModel)", run("[1, 2, x]\n", model="builtins:list"), [])
# --- type highlighting -------------------------------------------------------
def types(text, model, loader=None):
    lines = text.splitlines()
    return [(lines[l][c:c + n], kind) for l, c, n, kind in w.type_tokens(text, model, loader)]

check("types: train config", types(BASE, M), [
    ("a", "string"), ("3", "integer"), ("64", "integer"), ("adam", "enum"), ("0.001", "float"),
    ("mlp", "enum"), ("64", "integer"), ("128", "integer"), ("x", "string")])
check("types: discriminated union picks the gp branch",
      types("surrogate: {kind: gp, kernel: rbf}\n", M), [("gp", "enum"), ("rbf", "string")])
TYPED = """name: n
count: 1
ratio: 2
version: 1
either: 5
maybe: null
color: blue
mode: slow
pair: [1, b]
weights: {a: 1.5}
inner: {flag: true, note: ~}
items:
  - flag: false
text: |
  line one
  line two
anything: 3
unknown_key: 4
"""
check("types: union, optional, enum, tuple, dict, block scalar", types(TYPED, "mypkg.typed:Typed"), [
    ("n", "string"), ("1", "integer"), ("2", "float"), ("1", "string"), ("5", "integer"),
    ("null", "null"), ("blue", "enum"), ("slow", "enum"), ("1", "integer"), ("b", "string"),
    ("1.5", "float"), ("true", "boolean"), ("~", "null"), ("false", "boolean"),
    ("line one", "string"), ("line two", "string")])
check("types: union member follows the YAML value", types("either: abc\n", "mypkg.typed:Typed"), [("abc", "string")])
check("types: non-discriminated union of models narrowed by keys",
      types("ab: {x: 1, b_only: 2}\n", "mypkg.typed:Typed"), [("1", "string"), ("2", "float")])
check("types: broken YAML -> no tokens", types("a: [1\n", M), [])
check("types: bad model -> no tokens", types(BASE, "mypkg.nope:X"), [])
check("types: TypeAdapter target with no item type", types("[1, x]\n", "builtins:list"), [])
# --- hover / go-to-definition ------------------------------------------------
FIXTURES = ROOT / "test" / "fixtures" / "mypkg"

def info(text, model, needle, offset=0):
    """Field info at the first occurrence of `needle` (plus offset) in text."""
    idx = text.index(needle) + offset
    line = text.count("\n", 0, idx)
    col = idx - (text.rfind("\n", 0, idx) + 1)
    return w.field_info(text, model, None, line, col)

def target_summary(res):
    lines = res and res["range"]
    out = []
    for t in (res or {}).get("targets", []):
        src = pathlib.Path(t["file"]).read_text().splitlines()[t["line"]] if t["file"] else None
        out.append((t["owner"], t["name"], t["type"], src.strip() if src else None))
    return out

check("info: key -> field, type and declaring line", target_summary(info(BASE, M, "lr")),
      [("Optimizer", "lr", "float", "lr: float")])
check("info: value -> same field", target_summary(info(BASE, M, "0.001", 2)),
      [("Optimizer", "lr", "float", "lr: float")])
check("info: alias key", target_summary(info(BASE, M, "run-name")),
      [("TrainConfig", "run_name", "str", 'run_name: str = Field(alias="run-name")')])
check("info: discriminated union member", target_summary(info("surrogate: {kind: gp, kernel: rbf}\n", M, "kernel")),
      [("GPSurrogate", "kernel", "str", "kernel: str")])
check("info: list element -> the list field", target_summary(info(BASE, M, "128")),
      [("MLPSurrogate", "hidden", "list[int]", "hidden: list[int]")])
check("info: union/literal type text", target_summary(info(BASE, M, "surrogate"))[0][2],
      "MLPSurrogate | GPSurrogate")
r = info(BASE, M, "lr")
check("info: range is the key", r["range"], {"start": [5, 2], "end": [5, 4]})
check("info: line/col point at the field name",
      (FIXTURES / "config.py").read_text().splitlines()[r["targets"][0]["line"]][r["targets"][0]["col"]:].startswith("lr:"), True)

T = "mypkg.typed:Typed"
check("info: inherited field found on the base class",
      target_summary(info("items:\n  - tag: t\n", T, "tag")), [("Inner", "tag", "str", 'tag: str = ""')])
c = info("count: 3\n", T, "count")["targets"][0]
check("info: description, constraints, required",
      (c["description"], c["constraints"], c["required"], c["default"]), ("How many.", ["Ge(ge=0)"], True, None))
c = info("maybe: 1\n", T, "maybe")["targets"][0]
check("info: default", (c["required"], c["default"]), (False, "None"))
check("info: optional type text", target_summary(info("maybe: 1\n", T, "maybe"))[0][2], "float | None")
check("info: non-discriminated union narrowed by keys",
      target_summary(info("ab: {x: 1, b_only: 2}\n", T, "x")), [("B", "x", "str", "x: str")])
check("info: dict entry -> the dict field", target_summary(info("weights: {a: 1.5}\n", T, "a:"))[0][:3],
      ("Typed", "weights", "dict[str, float]"))
check("info: unknown key -> None", info("nope: 1\n", T, "nope"), None)
check("info: broken YAML -> None", info("a: [1\n", M, "a"), None)
m = info("# pydantic-model: mypkg.typed:Typed\nname: n\n", T, "Typed")
check("info: modeline -> model class", (m["targets"][0]["kind"], m["targets"][0]["name"],
      (FIXTURES / "typed.py").read_text().splitlines()[m["targets"][0]["line"]]),
      ("model", "mypkg.typed.Typed", "class Typed(BaseModel):"))
check("info: model docstring is its own, not BaseModel's",
      w.field_info("# pydantic-model: mypkg.typed:Inner\n", T, None, 0, 25)["targets"][0]["description"], "A nested model.")
# --- completion ---------------------------------------------------------------
def complete(text, model=M):
    """Complete at the '|' marker; returns (labels, result)."""
    idx = text.index("|")
    text = text[:idx] + text[idx + 1:]
    line = text.count("\n", 0, idx)
    col = idx - (text.rfind("\n", 0, idx) + 1)
    res = w.complete(text, model, line, col)
    # in the order VS Code shows them: by sort key
    return ([i["label"] for i in sorted(res["items"], key=lambda i: i["sort"])] if res else None), res

labels, res = complete("|")
check("complete: root fields, required first, aliases used",
      labels, ["run-name", "epochs", "batch_size", "optimizer", "surrogate", "inputs"])
check("complete: keys already present are left out",
      complete("run-name: a\nepochs: 3\n|\ninputs: []\n")[0], ["batch_size", "optimizer", "surrogate"])
labels, res = complete("optimizer:\n  name: adam\n  l|\n")
check("complete: nested model, typed word kept", (labels, res["start"]), (["lr"], 2))
check("complete: invalid YAML above and below is fine",
      complete("epochs: [\noptimizer:\n  |\nbad: : :\n")[0], ["name", "lr"])
check("complete: discriminated union narrowed by the tag",
      complete("surrogate:\n  kind: gp\n  |\n")[0], ["kernel"])
check("complete: union without tag offers every member's fields",
      complete("surrogate:\n  |\n")[0], ["kind", "hidden", "kernel"])
T = "mypkg.typed:Typed"
check("complete: list item mapping",
      complete("items:\n  - flag: true\n    |\n", T)[0], ["tag", "note"])
check("complete: new list item", complete("items:\n  - flag: true\n  - |\n", T)[0], ["flag", "tag", "note"])
check("complete: compact list (dash at the key's column)",
      complete("items:\n- flag: true\n  |\n", T)[0], ["tag", "note"])
check("complete: after a compact list, back at the root",
      complete("items:\n- flag: true\nco|\n", T)[0][:2], ["name", "count"])
check("complete: modeline and comments ignored",
      complete("# pydantic-model: mypkg.typed:Typed\n# note\ninner:\n  # c\n  |\n", T)[0], ["flag", "tag", "note"])
check("complete: dict of floats -> no key suggestions", complete("weights:\n  |\n", T)[0], [])
check("complete: Literal value", complete("optimizer:\n  name: |\n")[0], ["adam", "sgd"])
check("complete: Enum value, partial word", (lambda r: (r[0], r[1]["start"]))(complete("color: bl|\n", T)), (["red", "blue"], 7))
check("complete: bool and Optional values", complete("inner:\n  flag: |\n", T)[0], ["true", "false"])
check("complete: no values for a plain str", complete("name: |\n", T)[0], [])
check("complete: list of Literal items", complete("modes:\n  - |\n", "mypkg.typed:Modes")[0], ["fast", "slow", "null"])
snips = {i["label"]: i["insert"] for i in complete("|", T)[1]["items"]}
check("complete: snippets", (snips["mode"], snips["inner"], snips["items"], snips["name"], snips["either"]),
      ("mode: ${1|fast,slow|}", "inner:\n\t$0", "items:\n\t- $0", "name: $0", "either: $0"))
check("complete: unknown parent -> nothing", complete("nope:\n  |\n", T)[0], [])
check("complete: inside a comment -> None", complete("# |\n", T)[0], None)
check("complete: bad model -> None", complete("|", "mypkg.nope:X")[0], None)
print("\nALL PASSED")
