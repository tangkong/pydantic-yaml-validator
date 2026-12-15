-- End-to-end test of the Neovim plugin against test/fixtures/repo, in headless Neovim.
-- Run through test/nvim/run.sh, which isolates Neovim's state/config directories:
--   test/nvim/run.sh [python-with-pydantic-and-pyyaml]

local repo = vim.fn.getcwd()
local python = _G.arg[1] or "python3"
assert(vim.env.XDG_STATE_HOME and vim.env.XDG_STATE_HOME:find("pydantic%-yaml%-nvim%-test"),
  "run this through test/nvim/run.sh so the trust store goes to a temporary directory")

vim.opt.rtp:prepend(repo)
vim.cmd("filetype on")
vim.cmd("runtime plugin/pydantic_yaml.lua")

local pyaml = require("pydantic_yaml")
local server = require("pydantic_yaml.server")
local fixture = repo .. "/test/fixtures/repo"
local TIMEOUT = 60000

local passed = 0
local function ok(name)
  passed = passed + 1
  print("ok " .. name)
end

local function check(cond, msg, ...)
  if not cond then
    error(msg:format(...), 2)
  end
end

local function open(rel)
  vim.cmd.edit(vim.fn.fnameescape(fixture .. "/" .. rel))
  local buf = vim.api.nvim_get_current_buf()
  if vim.bo[buf].filetype ~= "yaml" then
    vim.bo[buf].filetype = "yaml"
  end
  check(vim.wait(5000, function()
    return #vim.lsp.get_clients({ bufnr = buf, name = server.NAME }) > 0
  end), "no %s client attached to %s", server.NAME, rel)
  return buf
end

local function diagnostic_codes(buf)
  local codes = {}
  for _, d in ipairs(vim.diagnostic.get(buf)) do
    codes[#codes + 1] = tostring(d.code)
  end
  table.sort(codes)
  return table.concat(codes, ",")
end

local function request(buf, method, line, character)
  local params = {
    textDocument = { uri = vim.uri_from_bufnr(buf) },
    position = { line = line, character = character },
  }
  local responses = vim.lsp.buf_request_sync(buf, method, params, TIMEOUT)
  for _, r in pairs(responses or {}) do
    check(not r.err, "%s failed: %s", method, vim.inspect(r.err))
    return r.result
  end
  error(method .. ": no response")
end

--- Waits until the worker has answered everything sent so far (it answers in
--- order), then lets scheduled diagnostics land.
local function settle(buf)
  request(buf, "textDocument/hover", 0, 0)
  vim.wait(200)
end

pyaml.setup({ python = python, require_trust = false })

-- ---- diagnostics from a glob binding in .vscode/settings.json --------------
local bad = open("configs/train/nested/bad.yml")
check(vim.wait(TIMEOUT, function()
  return #vim.diagnostic.get(bad) > 0
end), "no diagnostics for bad.yml; log:\n%s", table.concat(require("pydantic_yaml.log").lines(), "\n"))
check(diagnostic_codes(bad) == "assertion_error,int_parsing,value_error", "codes: %s", diagnostic_codes(bad))
local epochs = vim.tbl_filter(function(d)
  return d.code == "int_parsing"
end, vim.diagnostic.get(bad))[1]
check(epochs.lnum == 1 and epochs.col == 8, "int_parsing at %d:%d, want 1:8", epochs.lnum, epochs.col)
check(epochs.source == "pydantic", "source %s", tostring(epochs.source))
ok("diagnostics (glob binding, JSONC settings)")

check(pyaml.status(bad) == "TrainConfig", "status %q", pyaml.status(bad))
check(pyaml.binding(bad).source:find("configs/train/", 1, true), "source %s", pyaml.binding(bad).source)
ok("status / binding")

-- ---- hover and go-to-definition ----------------------------------------------
local hover = request(bad, "textDocument/hover", 1, 2)
check(hover and hover.contents.value:find("TrainConfig.epochs: int", 1, true), "hover: %s", vim.inspect(hover))
check(hover.contents.value:find("required", 1, true), "hover facts: %s", hover.contents.value)
ok("hover")

local defs = request(bad, "textDocument/definition", 4, 3) -- optimizer.name
check(defs and #defs == 1 and defs[1].uri:find("mypkg/config.py$"), "definition: %s", vim.inspect(defs))
local def_line = vim.fn.readfile(vim.uri_to_fname(defs[1].uri))[defs[1].range.start.line + 1]
check(def_line:find("name: Literal", 1, true), "definition line: %s", def_line)
ok("definition")

-- ---- editing revalidates (debounced) -----------------------------------------
vim.api.nvim_buf_set_lines(bad, 1, 2, false, { "epochs: 10" })
check(vim.wait(TIMEOUT, function()
  return diagnostic_codes(bad) == "assertion_error,value_error"
end), "after the edit: %s", diagnostic_codes(bad))
ok("revalidates on change")

-- ---- type highlighting (semantic tokens) -----------------------------------
local good = open("configs/train/good.yaml")
local tokens = request(good, "textDocument/semanticTokens/full", 0, 0)
local by_pos, line, col = {}, 0, 0
for i = 1, #tokens.data, 5 do
  local dl, dc, _, kind = tokens.data[i], tokens.data[i + 1], tokens.data[i + 2], tokens.data[i + 3]
  line = line + dl
  col = dl == 0 and col + dc or dc
  by_pos[("%d:%d"):format(line, col)] = server.TOKEN_TYPES[kind + 1]
end
check(by_pos["0:10"] == "pydanticString", "run-name value: %s", vim.inspect(by_pos))
check(by_pos["1:8"] == "pydanticInteger", "epochs value: %s", vim.inspect(by_pos))
check(by_pos["3:18"] == "pydanticEnum", "optimizer.name value: %s", vim.inspect(by_pos))
check(by_pos["3:28"] == "pydanticFloat", "optimizer.lr value: %s", vim.inspect(by_pos))
ok("semantic tokens")
settle(good)
check(#vim.diagnostic.get(good) == 0, "good.yaml: %s", diagnostic_codes(good))
ok("valid file has no diagnostics")

-- ---- modeline binding, and pydanticYaml.env with ${workspaceFolder} ----------
local jitter = open("studies/jitter.yaml")
settle(jitter)
check(#vim.diagnostic.get(jitter) == 0, "jitter.yaml: %s", vim.inspect(vim.diagnostic.get(jitter)))
check(pyaml.status(jitter) == "Study", "status %q", pyaml.status(jitter))
ok("modeline binding and env setting")

-- ---- unbound files are left alone --------------------------------------------
local k8s = open("deploy/k8s.yaml")
settle(k8s)
check(#vim.diagnostic.get(k8s) == 0 and pyaml.status(k8s) == "", "k8s.yaml should be unbound")
ok("unbound file")

-- ---- completion (unsaved buffer under a bound glob) ----------------------------
vim.cmd.edit(vim.fn.fnameescape(fixture .. "/configs/train/new-unsaved.yaml"))
local new = vim.api.nvim_get_current_buf()
vim.bo[new].filetype = "yaml"
check(vim.wait(5000, function()
  return #vim.lsp.get_clients({ bufnr = new, name = server.NAME }) > 0
end), "no client for the new buffer")
vim.api.nvim_buf_set_lines(new, 0, -1, false, { "epochs: 3", "", "optimizer:", "  name: " })
local function labels(result)
  local out = {}
  for _, item in ipairs(result and result.items or {}) do
    out[#out + 1] = item.label
  end
  table.sort(out)
  return table.concat(out, ",")
end
local keys = request(new, "textDocument/completion", 1, 0)
local key_labels = labels(keys)
check(key_labels:find("run-name", 1, true) and key_labels:find("batch_size", 1, true), "keys: %s", key_labels)
check(not key_labels:find("epochs", 1, true), "present key offered again: %s", key_labels)
check(keys.items[1].insertTextFormat == 2 and keys.items[1].textEdit, "snippet item: %s", vim.inspect(keys.items[1]))
local values = request(new, "textDocument/completion", 3, 8)
check(labels(values) == "adam,sgd", "values: %s", labels(values))
ok("completion")

-- ---- worker errors become a diagnostic, and restart picks up new settings ------
vim.api.nvim_set_current_buf(bad)
pyaml.setup({ python = repo .. "/does/not/exist/python", require_trust = false })
check(vim.wait(TIMEOUT, function()
  return diagnostic_codes(bad) == "worker-error"
end), "expected a worker-error diagnostic, got %s", diagnostic_codes(bad))
pyaml.setup({ python = python, require_trust = false })
check(vim.wait(TIMEOUT, function()
  return diagnostic_codes(bad) == "assertion_error,value_error"
end), "after restart: %s", diagnostic_codes(bad))
ok("worker error and restart")

-- ---- trust: declining means no worker and no diagnostics ----------------------
local select_calls = 0
vim.ui.select = function(_, _, on_choice)
  select_calls = select_calls + 1
  on_choice("Not now")
end
pyaml.setup({ python = python }) -- require_trust defaults to true
check(vim.wait(TIMEOUT, function()
  return select_calls > 0 and #vim.diagnostic.get(bad) == 0
end), "declining trust should clear diagnostics (asked %d times)", select_calls)
check(not server.servers[require("pydantic_yaml.config").root_for(vim.api.nvim_buf_get_name(bad))].worker,
  "no worker without trust")
local asked = select_calls
pyaml.validate()
vim.wait(300)
check(select_calls == asked, "asked again in the same session")
vim.ui.select = function(_, _, on_choice)
  on_choice("Trust this folder")
end
pyaml.trust(true)
check(vim.wait(TIMEOUT, function()
  return diagnostic_codes(bad) == "assertion_error,value_error"
end), "after trusting: %s", diagnostic_codes(bad))
ok("trust gate")

print(("all %d nvim tests passed"):format(passed))
vim.cmd("qall!")
