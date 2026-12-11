-- Plain-Lua tests for lua/pydantic_yaml/util.lua (no Neovim needed):
--   lua test/nvim/test_util.lua
-- The glob and JSONC cases are the ones test/test_check.py runs against the CLI,
-- so the Neovim plugin and the CLI agree on which files a setting binds.

package.path = "./lua/?.lua;./lua/?/init.lua;" .. package.path
local util = require("pydantic_yaml.util")

local function ok(name)
  print("ok " .. name)
end

local function eq(got, want, what)
  if got ~= want then
    error(("%s: got %s, want %s"):format(what, tostring(got), tostring(want)), 2)
  end
end

-- ---- globs ---------------------------------------------------------------
local cases = {
  { "*.yaml", "a.yaml", true }, { "*.yaml", "dir/a.yaml", false },
  { "**/*.yaml", "a.yaml", true }, { "**/*.yaml", "x/y/a.yaml", true },
  { "configs/**/*.yaml", "configs/a.yaml", true }, { "configs/**/*.yaml", "configs/x/y/a.yaml", true },
  { "configs/**/*.yaml", "other/configs/a.yaml", false },
  { "configs/**", "configs/x/y.txt", true },
  { "**/*.{yaml,yml}", "a/b.yml", true }, { "**/*.{yaml,yml}", "a/b.json", false },
  { "/configs/*.yaml", "configs/a.yaml", true },
  { "c?nfig.yaml", "config.yaml", true }, { "c?nfig.yaml", "c/nfig.yaml", false },
  { "run[0-9].yaml", "run3.yaml", true }, { "run[!0-9].yaml", "runx.yaml", true }, { "run[!0-9].yaml", "run3.yaml", false },
  { "a.b.yaml", "aXb.yaml", false }, -- dots are literal
  { "**", "anything/at/all", true },
  -- extra cases for this matcher
  { "{configs,studies}/**/*.{yaml,yml}", "studies/x/a.yml", true },
  { "{configs,studies}/**/*.{yaml,yml}", "deploy/a.yml", false },
  { "a{b,{c,d}}e.yaml", "ade.yaml", true },
  { "configs\\*.yaml", "configs/a.yaml", true }, -- Windows separators
  { "*", "", true }, { "x*", "x", true }, { "*.yaml", ".yaml", true },
  { "unclosed[.yaml", "unclosed[.yaml", true },
}
for _, c in ipairs(cases) do
  eq(util.glob_match(c[1], c[2]), c[3], ("glob %q vs %q"):format(c[1], c[2]))
end
ok(("globs (%d cases)"):format(#cases))

-- ---- JSONC ----------------------------------------------------------------
local NULL = setmetatable({}, { __tostring = function() return "null" end })
local j = util.parse_jsonc('// c\n{"u": "http://x//y", /* b */ "s": "a\\"//b", "l": [1, 2,], }', NULL)
eq(j.u, "http://x//y", "url with //")
eq(j.s, 'a"//b', "escaped quote then //")
eq(#j.l, 2, "trailing comma in array")
eq(j.l[2], 2, "array value")
eq(next(util.parse_jsonc("", NULL)), nil, "empty document")
local o = util.parse_jsonc('{"z": 1, "a": null, "m": {"b": true, "a": false}, "e": "\\u00e9\\ud83d\\ude00", "n": -1.5e2}', NULL)
eq(table.concat(util.keys(o), ","), "z,a,m,e,n", "key order kept")
eq(table.concat(util.keys(o.m), ","), "b,a", "nested key order kept")
eq(o.a, NULL, "null sentinel")
eq(o.e, "é😀", "unicode escapes and surrogate pairs")
eq(o.n, -150, "number")
for _, bad in ipairs({ "{", '{"a" 1}', '{"a": 1} x', '["a"', "{'a': 1}" }) do
  eq(pcall(util.parse_jsonc, bad, NULL), false, "rejects " .. bad)
end
ok("jsonc")

-- ---- the fixture repo's settings ------------------------------------------
local f = assert(io.open("test/fixtures/repo/.vscode/settings.json"))
local settings = util.parse_jsonc(f:read("*a"), NULL)
f:close()
local models = settings["pydanticYaml.models"]
eq(util.resolve_model("a: 1", "configs/train/nested/bad.yml", models).model, "mypkg.config:TrainConfig", "glob binding")
eq(util.resolve_model("a: 1", "deploy/k8s.yaml", models), nil, "unbound file")
eq(util.resolve_model("# pydantic-model: mypkg.studies:Study\n", "configs/train/x.yaml", models).model,
  "mypkg.studies:Study", "modeline wins over glob")
ok("fixture settings")

-- ---- model bindings --------------------------------------------------------
eq(util.modeline(("x: 1\n"):rep(29) .. "  # pydantic-model:   a.b:C  \n"), "a.b:C", "modeline on line 30")
eq(util.modeline(("x: 1\n"):rep(30) .. "# pydantic-model: a.b:C\n"), nil, "modeline past line 30")
eq(util.modeline("x: '# pydantic-model: a.b:C'"), nil, "modeline must start the line")
local ordered = util.parse_jsonc('{"first:M": "configs/**", "second:M": "configs/a.yaml"}', NULL)
eq(util.resolve_model("", "configs/a.yaml", ordered).model, "first:M", "first glob in written order wins")
eq(util.resolve_model("", "configs/a.yaml", { { "second:M", "configs/a.yaml" }, { "first:M", { "configs/**" } } }).model,
  "second:M", "list form keeps order")
eq(util.resolve_model("", "configs/a.yaml", { ["b:M"] = "configs/**", ["a:M"] = "configs/**" }).model,
  "a:M", "plain Lua map is sorted by model")
eq(util.short_model_name("pkg.mod:TrainConfig"), "TrainConfig", "short name with colon")
eq(util.short_model_name("pkg.mod.TrainConfig"), "TrainConfig", "short name dotted")
ok("bindings")

-- ---- environment helpers -----------------------------------------------------
local env = { HOME = "/home/u" }
eq(util.expand_vars("${workspaceFolder}/data:${env:HOME}:${env:NOPE}", "/r%1", function(n) return env[n] end),
  "/r%1/data:/home/u:", "expand_vars (and '%' in the root is literal)")
local px = util.pixi_env_of("/proj/.pixi/envs/dev/bin/python")
eq(px.project_root, "/proj", "pixi project root")
eq(px.env_name, "dev", "pixi env name")
eq(util.pixi_env_of("/proj/.venv/bin/python"), nil, "not pixi")
ok("environment helpers")
