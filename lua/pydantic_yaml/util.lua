-- Pure helpers with no `vim` dependency, so they can be tested with plain Lua
-- (test/nvim/test_util.lua). Behaviour mirrors python/pydantic_yaml_check.py.

local M = {}

M.MODELINE_SCAN_LINES = 30

-- --------------------------------------------------------------------------- --
-- Which model a file declares
-- --------------------------------------------------------------------------- --

--- The model from a `# pydantic-model: pkg.mod:Class` comment in the first 30 lines.
---@param text string
---@return string?
function M.modeline(text)
  local n = 0
  for line in (text .. "\n"):gmatch("([^\n]*)\n") do
    n = n + 1
    if n > M.MODELINE_SCAN_LINES then
      break
    end
    local model = line:match("^%s*#%s*pydantic%-model:%s*(%S+)")
    if model then
      return model
    end
  end
  return nil
end

--- 'pkg.mod:TrainConfig' -> 'TrainConfig'.
---@param spec string
---@return string
function M.short_model_name(spec)
  local tail = spec:match(":([^:]*)$") or spec:match("([^%.]*)$")
  return (tail and tail ~= "") and tail or spec
end

-- --------------------------------------------------------------------------- --
-- Globs, with VS Code semantics: `*` stays in one folder, `**` crosses folders,
-- `{a,b}` alternates, `?` is one character, `[...]` / `[!...]` is a class.
-- --------------------------------------------------------------------------- --

--- Expands the first top-level `{a,b}` group, recursively.
local function expand_braces(pattern)
  local depth, open = 0, nil
  for i = 1, #pattern do
    local c = pattern:sub(i, i)
    if c == "{" then
      if depth == 0 then
        open = i
      end
      depth = depth + 1
    elseif c == "}" and depth > 0 then
      depth = depth - 1
      if depth == 0 then
        local body, alts, d, start = pattern:sub(open + 1, i - 1), {}, 0, 1
        for j = 1, #body do
          local b = body:sub(j, j)
          if b == "{" then
            d = d + 1
          elseif b == "}" then
            d = d - 1
          elseif b == "," and d == 0 then
            alts[#alts + 1] = body:sub(start, j - 1)
            start = j + 1
          end
        end
        alts[#alts + 1] = body:sub(start)
        local out = {}
        for _, alt in ipairs(alts) do
          for _, e in ipairs(expand_braces(pattern:sub(1, open - 1) .. alt .. pattern:sub(i + 1))) do
            out[#out + 1] = e
          end
        end
        return out
      end
    end
  end
  return { pattern }
end

local function class_matches(body, ch)
  local negate = false
  local first = body:sub(1, 1)
  if first == "!" or first == "^" then
    negate, body = true, body:sub(2)
  end
  local hit, i = false, 1
  while i <= #body do
    local lo = body:sub(i, i)
    if body:sub(i + 1, i + 1) == "-" and i + 2 <= #body then
      if ch >= lo and ch <= body:sub(i + 2, i + 2) then
        hit = true
      end
      i = i + 3
    else
      if ch == lo then
        hit = true
      end
      i = i + 1
    end
  end
  return hit ~= negate
end

local function match_from(pat, pi, str, si)
  while true do
    if pi > #pat then
      return si > #str
    end
    local c = pat:sub(pi, pi)
    if c == "*" then
      if pat:sub(pi + 1, pi + 1) == "*" then
        if pat:sub(pi + 2, pi + 2) == "/" then
          -- '**/' matches zero or more whole folders
          if match_from(pat, pi + 3, str, si) then
            return true
          end
          for j = si, #str do
            if str:sub(j, j) == "/" and match_from(pat, pi + 3, str, j + 1) then
              return true
            end
          end
          return false
        end
        for j = si, #str + 1 do
          if match_from(pat, pi + 2, str, j) then
            return true
          end
        end
        return false
      end
      for j = si, #str + 1 do
        if match_from(pat, pi + 1, str, j) then
          return true
        end
        if str:sub(j, j) == "/" then
          return false
        end
      end
      return false
    elseif c == "?" then
      if si > #str or str:sub(si, si) == "/" then
        return false
      end
      pi, si = pi + 1, si + 1
    elseif c == "[" and pat:find("]", pi + 1, true) then
      local close = pat:find("]", pi + 1, true)
      local ch = str:sub(si, si)
      if si > #str or ch == "/" or not class_matches(pat:sub(pi + 1, close - 1), ch) then
        return false
      end
      pi, si = close + 1, si + 1
    else
      if str:sub(si, si) ~= c then
        return false
      end
      pi, si = pi + 1, si + 1
    end
  end
end

local glob_cache = {}

--- Does `path` (relative to the project root, `/`-separated) match `pattern`?
---@param pattern string
---@param path string
---@return boolean
function M.glob_match(pattern, path)
  local alts = glob_cache[pattern]
  if not alts then
    alts = expand_braces((pattern:gsub("\\", "/"):gsub("^/+", "")))
    glob_cache[pattern] = alts
  end
  for _, p in ipairs(alts) do
    if match_from(p, 1, path, 1) then
      return true
    end
  end
  return false
end

-- --------------------------------------------------------------------------- --
-- JSONC (VS Code settings allow comments and trailing commas). Objects keep
-- their key order, since the first matching `pydanticYaml.models` glob wins.
-- --------------------------------------------------------------------------- --

local key_order = setmetatable({}, { __mode = "k" })

--- Keys of a parsed JSON object in the order written (sorted for plain tables).
---@param obj table
---@return string[]
function M.keys(obj)
  if key_order[obj] then
    return key_order[obj]
  end
  local keys = {}
  for k in pairs(obj) do
    keys[#keys + 1] = k
  end
  table.sort(keys, function(a, b)
    return tostring(a) < tostring(b)
  end)
  return keys
end

local function utf8_char(cp)
  if cp < 0x80 then
    return string.char(cp)
  elseif cp < 0x800 then
    return string.char(0xC0 + math.floor(cp / 0x40), 0x80 + cp % 0x40)
  elseif cp < 0x10000 then
    return string.char(0xE0 + math.floor(cp / 0x1000), 0x80 + math.floor(cp / 0x40) % 0x40, 0x80 + cp % 0x40)
  end
  return string.char(
    0xF0 + math.floor(cp / 0x40000),
    0x80 + math.floor(cp / 0x1000) % 0x40,
    0x80 + math.floor(cp / 0x40) % 0x40,
    0x80 + cp % 0x40
  )
end

local ESCAPES = { ['"'] = '"', ["\\"] = "\\", ["/"] = "/", b = "\b", f = "\f", n = "\n", r = "\r", t = "\t" }

--- Parses JSONC. `null` is returned as `null_value` (pass `vim.NIL` to keep null keys).
---@param text string
---@param null_value any
---@return any
function M.parse_jsonc(text, null_value)
  local pos = 1

  local function fail(msg)
    local line = select(2, text:sub(1, pos):gsub("\n", "")) + 1
    error(("JSON: %s at line %d"):format(msg, line), 0)
  end

  local function skip()
    while true do
      local _, e = text:find("^[ \t\r\n]+", pos)
      if e then
        pos = e + 1
      end
      if text:sub(pos, pos + 1) == "//" then
        local nl = text:find("\n", pos, true)
        pos = nl and nl + 1 or #text + 1
      elseif text:sub(pos, pos + 1) == "/*" then
        local close = text:find("*/", pos + 2, true)
        pos = close and close + 2 or #text + 1
      else
        return
      end
    end
  end

  local value

  local function string_value()
    pos = pos + 1 -- opening quote
    local out = {}
    while true do
      local c = text:sub(pos, pos)
      if c == "" then
        fail("unterminated string")
      elseif c == '"' then
        pos = pos + 1
        return table.concat(out)
      elseif c == "\\" then
        local e = text:sub(pos + 1, pos + 1)
        if e == "u" then
          local cp = tonumber(text:sub(pos + 2, pos + 5), 16) or fail("bad \\u escape")
          pos = pos + 6
          if cp >= 0xD800 and cp <= 0xDBFF and text:sub(pos, pos + 1) == "\\u" then
            local lo = tonumber(text:sub(pos + 2, pos + 5), 16)
            if lo and lo >= 0xDC00 and lo <= 0xDFFF then
              cp = 0x10000 + (cp - 0xD800) * 0x400 + (lo - 0xDC00)
              pos = pos + 6
            end
          end
          out[#out + 1] = utf8_char(cp)
        else
          out[#out + 1] = ESCAPES[e] or fail("bad escape \\" .. e)
          pos = pos + 2
        end
      else
        out[#out + 1] = c
        pos = pos + 1
      end
    end
  end

  local function container(close, read_item)
    pos = pos + 1
    while true do
      skip()
      if text:sub(pos, pos) == close then
        pos = pos + 1
        return
      end
      read_item()
      skip()
      local c = text:sub(pos, pos)
      if c == "," then
        pos = pos + 1
      elseif c ~= close then
        fail(("expected ',' or '%s'"):format(close))
      end
    end
  end

  value = function()
    skip()
    local c = text:sub(pos, pos)
    if c == "{" then
      local obj, order = {}, {}
      container("}", function()
        if text:sub(pos, pos) ~= '"' then
          fail("expected a key")
        end
        local key = string_value()
        skip()
        if text:sub(pos, pos) ~= ":" then
          fail("expected ':'")
        end
        pos = pos + 1
        if obj[key] == nil then
          order[#order + 1] = key
        end
        obj[key] = value()
      end)
      key_order[obj] = order
      return obj
    elseif c == "[" then
      local arr = {}
      container("]", function()
        arr[#arr + 1] = value()
      end)
      return arr
    elseif c == '"' then
      return string_value()
    end
    for word, v in pairs({ ["true"] = true, ["false"] = false, ["null"] = null_value }) do
      if text:sub(pos, pos + #word - 1) == word then
        pos = pos + #word
        return v
      end
    end
    local num = text:match("^-?%d+%.?%d*[eE]?[-+]?%d*", pos)
    if num and num ~= "" and num ~= "-" then
      pos = pos + #num
      return tonumber(num) or fail("bad number")
    end
    fail(c == "" and "unexpected end" or ("unexpected '" .. c .. "'"))
  end

  skip()
  if pos > #text then
    local empty = {}
    key_order[empty] = {}
    return empty
  end
  local result = value()
  skip()
  if pos <= #text then
    fail("trailing characters")
  end
  return result
end

-- --------------------------------------------------------------------------- --
-- Settings helpers
-- --------------------------------------------------------------------------- --

--- Normalises `models` into an ordered list of { model, { globs } }.
--- Accepts a JSON object (ordered), a Lua map (sorted by model name) or a list of
--- `{ "pkg.mod:Model", "glob" | { "glob", ... } }` pairs (ordered).
---@param models table?
---@return { [1]: string, [2]: string[] }[]
function M.model_glob_pairs(models)
  local out = {}
  if type(models) ~= "table" then
    return out
  end
  local function globs_of(g)
    return type(g) == "table" and g or { g }
  end
  if models[1] ~= nil then
    for _, pair in ipairs(models) do
      out[#out + 1] = { pair[1], globs_of(pair[2]) }
    end
  else
    for _, model in ipairs(M.keys(models)) do
      out[#out + 1] = { model, globs_of(models[model]) }
    end
  end
  return out
end

--- Which model applies to a file: the modeline, else the first matching glob.
---@param text string
---@param rel_path string? path relative to the project root, `/`-separated
---@param models table?
---@return { model: string, source: string }?
function M.resolve_model(text, rel_path, models)
  local from_modeline = M.modeline(text)
  if from_modeline then
    return { model = from_modeline, source = "modeline" }
  end
  if not rel_path then
    return nil
  end
  for _, pair in ipairs(M.model_glob_pairs(models)) do
    for _, glob in ipairs(pair[2]) do
      if M.glob_match(glob, rel_path) then
        return { model = pair[1], source = ("setting (%s)"):format(glob) }
      end
    end
  end
  return nil
end

--- Expands `${workspaceFolder}` and `${env:NAME}` (looked up with `getenv`; unset -> "").
---@param value string
---@param root string
---@param getenv fun(name: string): string?
---@return string
function M.expand_vars(value, root, getenv)
  value = value:gsub("%${workspaceFolder}", function()
    return root
  end)
  return (value:gsub("%${env:([^}]+)}", function(name)
    return getenv(name) or ""
  end))
end

--- If `python` lives in `<project>/.pixi/envs/<name>/...`, its project root and env name.
---@param python string
---@return { project_root: string, env_name: string }?
function M.pixi_env_of(python)
  local root, name = python:match("^(.-)[\\/]%.pixi[\\/]envs[\\/]([^\\/]+)[\\/]")
  if root then
    return { project_root = root, env_name = name }
  end
  return nil
end

return M
