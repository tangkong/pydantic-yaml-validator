-- An in-process language server (vim.lsp.start with a Lua function as `cmd`).
-- It answers LSP requests by asking the Python worker, so diagnostics, hover,
-- go-to-definition, completion and semantic tokens use Neovim's own LSP features.
--
-- Positions: the worker counts columns in Python code points, so the server
-- declares positionEncoding "utf-32" and the client converts for us.

local config = require("pydantic_yaml.config")
local env = require("pydantic_yaml.env")
local log = require("pydantic_yaml.log")
local trust = require("pydantic_yaml.trust")
local util = require("pydantic_yaml.util")
local Worker = require("pydantic_yaml.worker")

local uv = vim.uv or vim.loop

local M = {}

M.NAME = "pydantic_yaml"

--- Worker kind (TYPE_KINDS in pydantic_yaml_worker.py) -> semantic token type.
--- Same names as the VS Code extension, so `@lsp.type.pydanticInteger` etc.
M.TOKEN_TYPES = { "pydanticString", "pydanticInteger", "pydanticFloat", "pydanticBoolean", "pydanticNull", "pydanticEnum" }
local TOKEN_INDEX = { string = 0, integer = 1, float = 2, boolean = 3, null = 4, enum = 5 }

local WORKER_SCRIPT = (function()
  local here = debug.getinfo(1, "S").source:sub(2) -- <repo>/lua/pydantic_yaml/server.lua
  local repo = vim.fs.dirname(vim.fs.dirname(vim.fs.dirname(here)))
  return repo .. "/python/pydantic_yaml_worker.py"
end)()
M.WORKER_SCRIPT = WORKER_SCRIPT

local LSP_ERRORS = { MethodNotFound = -32601, RequestFailed = -32803 }

--- Running servers by project root, for commands and the statusline.
---@type table<string, pydantic_yaml.Server>
M.servers = {}

---@class pydantic_yaml.Doc
---@field text string
---@field version integer
---@field path string?
---@field binding { model: string, source: string }?

---@class pydantic_yaml.Server
local Server = {}
Server.__index = Server

function Server.new(root, dispatchers)
  local self = setmetatable({
    root = root,
    dispatchers = dispatchers,
    docs = {}, ---@type table<string, pydantic_yaml.Doc>
    timers = {},
    next_id = 1,
    waiting = {}, -- callbacks waiting for a worker
    closing = false,
  }, Server)
  self:load_settings()
  return self
end

function Server:load_settings()
  self.settings, self.settings_file = config.project_settings(self.root)
end

function Server:log(msg)
  log.write(("%s: %s"):format(vim.fn.fnamemodify(self.root, ":t"), msg))
end

-- --------------------------------------------------------------------------- --
-- Documents and model bindings
-- --------------------------------------------------------------------------- --

---@return pydantic_yaml.Doc?
function Server:doc(uri)
  local doc = self.docs[uri]
  if doc then
    local rel = doc.path and config.relative(self.root, doc.path)
    doc.binding = util.resolve_model(doc.text, rel, self.settings.models)
  end
  return doc
end

function Server:loader()
  local loader = self.settings.yamlLoader
  return (type(loader) == "string" and loader ~= "") and loader or nil
end

-- --------------------------------------------------------------------------- --
-- The worker
-- --------------------------------------------------------------------------- --

--- Calls `cb(err, worker)`; the first call checks trust and builds the environment.
--- err is "untrusted" or "restarted" when no worker will come.
function Server:with_worker(cb)
  if self.worker then
    return cb(nil, self.worker)
  end
  table.insert(self.waiting, cb)
  if self.generation then
    return -- already being created
  end
  local generation = {}
  self.generation = generation
  local function current()
    return self.generation == generation and not self.closing
  end
  trust.ensure(self.root, function(trusted)
    if not current() then
      return -- release_waiting() already answered the callers
    end
    if not trusted then
      return self:release_waiting("untrusted")
    end
    local python, source = env.resolve_python(self.root, self.settings)
    self:log(("python: %s (from %s)"):format(python, source))
    self.python = python
    env.build(python, self.root, self.settings, function(worker_env)
      if not current() then
        return
      end
      self.worker = Worker.new({
        python = python,
        script = WORKER_SCRIPT,
        extra_paths = env.extra_paths(self.root, self.settings),
        cwd = self.root,
        env = worker_env,
        timeout_ms = tonumber(self.settings.timeoutMs) or 60000,
        name = vim.fn.fnamemodify(self.root, ":t"),
      })
      self:release_waiting(nil, self.worker)
    end)
  end)
end

--- Answers everyone waiting for a worker; the next with_worker() starts afresh.
function Server:release_waiting(err, worker)
  local waiting = self.waiting
  self.waiting = {}
  if not worker then
    self.generation = nil
  end
  for _, w in ipairs(waiting) do
    w(err, worker)
  end
end

--- Calls `cb(err, response)` for a worker request.
function Server:ask(body, cb)
  self:with_worker(function(err, worker)
    if err then
      return cb(err)
    end
    worker:request(body, cb)
  end)
end

--- Stops the worker; the next request starts a new one with fresh settings.
function Server:restart(reason)
  self:log("restarting worker: " .. reason)
  self:release_waiting("restarted")
  if self.worker then
    self.worker:kill("stopped")
    self.worker = nil
  end
  self:load_settings()
  for uri in pairs(self.docs) do
    self:validate(uri)
  end
  -- Declared types may have changed with the models.
  pcall(self.dispatchers.server_request, "workspace/semanticTokens/refresh", nil)
end

-- --------------------------------------------------------------------------- --
-- Diagnostics
-- --------------------------------------------------------------------------- --

local function lsp_range(r)
  return {
    start = { line = r.start[1], character = r.start[2] },
    ["end"] = { line = r["end"][1], character = r["end"][2] },
  }
end

function Server:publish(uri, version, diagnostics)
  vim.schedule(function()
    self.dispatchers.notification("textDocument/publishDiagnostics", {
      uri = uri,
      version = version,
      diagnostics = diagnostics,
    })
  end)
end

---@param uri string
---@param on_unbound? fun() called when no model applies to the file
function Server:validate(uri, on_unbound)
  local doc = self:doc(uri)
  if not doc then
    return
  end
  if self.settings.enable == false or not doc.binding then
    self:publish(uri, doc.version, {})
    if on_unbound and not doc.binding then
      on_unbound()
    end
    return
  end
  local version, text, model = doc.version, doc.text, doc.binding.model
  self:ask({ op = "validate", text = text, model = model, loader = self:loader() }, function(err, res)
    local current = self.docs[uri]
    if not current or current.version ~= version or self.closing then
      return -- a newer edit is being validated, or the buffer closed
    end
    if err == "worker stopped" then
      return -- restart() killed it and is validating again
    end
    if err == "untrusted" or err == "restarted" then
      return self:publish(uri, version, {})
    end
    if err then
      local message = ("pydantic-yaml: %s. See :PydanticYaml log."):format(err)
      self:log(message)
      return self:publish(uri, version, {
        {
          range = { start = { line = 0, character = 0 }, ["end"] = { line = 0, character = 1 } },
          severity = vim.lsp.protocol.DiagnosticSeverity.Error,
          message = message,
          source = "pydantic",
          code = "worker-error",
        },
      })
    end
    local diagnostics = {}
    for _, d in ipairs(res.diagnostics or {}) do
      diagnostics[#diagnostics + 1] = {
        range = lsp_range(d.range),
        severity = d.severity == "warning" and vim.lsp.protocol.DiagnosticSeverity.Warning
          or vim.lsp.protocol.DiagnosticSeverity.Error,
        message = d.message,
        source = "pydantic",
        code = d.code,
      }
    end
    self:publish(uri, version, diagnostics)
  end)
end

function Server:schedule_validation(uri)
  local timer = self.timers[uri]
  if timer then
    timer:stop()
  else
    timer = uv.new_timer()
    self.timers[uri] = timer
  end
  timer:start(tonumber(self.settings.debounceMs) or 400, 0, vim.schedule_wrap(function()
    self:validate(uri)
  end))
end

function Server:drop_timer(uri)
  local timer = self.timers[uri]
  if timer then
    self.timers[uri] = nil
    timer:stop()
    timer:close()
  end
end

-- --------------------------------------------------------------------------- --
-- Hover and go-to-definition
-- --------------------------------------------------------------------------- --

function Server:relpath(file)
  return config.relative(self.root, file) or vim.fn.fnamemodify(file, ":~")
end

function Server:hover_markdown(t)
  local out = {}
  if t.kind == "model" then
    out[#out + 1] = "```python\nclass " .. t.name .. "\n```"
  else
    out[#out + 1] = ("```python\n%s.%s: %s\n```"):format(t.owner, t.name, t.type)
    local facts = {}
    if t.alias then
      facts[#facts + 1] = ("alias `%s`"):format(t.alias)
    end
    facts[#facts + 1] = t.required and "required" or ("default `%s`"):format(tostring(t.default))
    for _, c in ipairs(t.constraints or {}) do
      facts[#facts + 1] = ("`%s`"):format(c)
    end
    out[#out + 1] = table.concat(facts, " · ")
  end
  if t.description then
    out[#out + 1] = t.description
  end
  if t.file and t.line then
    out[#out + 1] = ("*%s:%d*"):format(self:relpath(t.file), t.line + 1)
  end
  return table.concat(out, "\n\n")
end

function Server:info_at(params, cb)
  local doc = self:doc(params.textDocument.uri)
  if not doc or not doc.binding or self.settings.enable == false then
    return cb(nil)
  end
  self:ask({
    op = "info",
    text = doc.text,
    model = doc.binding.model,
    loader = self:loader(),
    line = params.position.line,
    col = params.position.character,
  }, function(err, res)
    if err then
      self:log("field lookup failed: " .. err)
      return cb(nil)
    end
    cb(res.info)
  end)
end

-- --------------------------------------------------------------------------- --
-- LSP request handlers: handler(params, reply) where reply(err, result)
-- --------------------------------------------------------------------------- --

local handlers = {}

function handlers.initialize(self, _, reply)
  reply(nil, {
    capabilities = {
      positionEncoding = "utf-32",
      textDocumentSync = { openClose = true, change = 1, save = { includeText = false } },
      hoverProvider = true,
      definitionProvider = true,
      completionProvider = { triggerCharacters = { ":", " ", "-" } },
      semanticTokensProvider = {
        legend = { tokenTypes = M.TOKEN_TYPES, tokenModifiers = {} },
        full = true,
      },
    },
    serverInfo = { name = "pydantic-yaml (in-process)" },
  })
end

function handlers.shutdown(self, _, reply)
  reply(nil, nil)
end

handlers["textDocument/hover"] = function(self, params, reply)
  self:info_at(params, function(info)
    if not info or not info.targets or #info.targets == 0 then
      return reply(nil, nil)
    end
    local sections = {}
    for _, t in ipairs(info.targets) do
      sections[#sections + 1] = self:hover_markdown(t)
    end
    reply(nil, {
      contents = { kind = "markdown", value = table.concat(sections, "\n\n---\n\n") },
      range = lsp_range(info.range),
    })
  end)
end

handlers["textDocument/definition"] = function(self, params, reply)
  self:info_at(params, function(info)
    local locations = {}
    for _, t in ipairs(info and info.targets or {}) do
      if t.file and t.line then
        local col = t.col or 0
        local name = t.kind == "model" and (t.name:match("([^%.]+)$") or t.name) or t.name
        locations[#locations + 1] = {
          uri = vim.uri_from_fname(t.file),
          range = {
            start = { line = t.line, character = col },
            ["end"] = { line = t.line, character = col + #name },
          },
        }
      end
    end
    reply(nil, locations)
  end)
end

handlers["textDocument/completion"] = function(self, params, reply)
  local doc = self:doc(params.textDocument.uri)
  if not doc or not doc.binding or self.settings.enable == false or self.settings.completion == false then
    return reply(nil, { isIncomplete = false, items = {} })
  end
  local pos = params.position
  self:ask({ op = "complete", text = doc.text, model = doc.binding.model, line = pos.line, col = pos.character },
    function(err, res)
      local result = not err and res and res.completion
      if err then
        self:log("completion failed: " .. err)
      end
      if not result then
        return reply(nil, { isIncomplete = false, items = {} })
      end
      local range = {
        start = { line = pos.line, character = result.start },
        ["end"] = { line = pos.line, character = pos.character },
      }
      local kinds = vim.lsp.protocol.CompletionItemKind
      local items = {}
      for _, it in ipairs(result.items or {}) do
        items[#items + 1] = {
          label = it.label,
          labelDetails = it.owner and { description = it.owner } or nil,
          kind = it.kind == "field" and kinds.Field or kinds.EnumMember,
          detail = it.detail,
          documentation = it.documentation and { kind = "markdown", value = it.documentation } or nil,
          sortText = it.sort,
          filterText = it.label,
          insertTextFormat = vim.lsp.protocol.InsertTextFormat.Snippet,
          textEdit = { range = range, newText = it.insert },
        }
      end
      reply(nil, { isIncomplete = false, items = items })
    end)
end

handlers["textDocument/semanticTokens/full"] = function(self, params, reply)
  local doc = self:doc(params.textDocument.uri)
  if not doc or not doc.binding or self.settings.enable == false or self.settings.typeHighlighting == false then
    return reply(nil, { data = {} })
  end
  self:ask({ op = "types", text = doc.text, model = doc.binding.model, loader = self:loader() }, function(err, res)
    if err then
      if err ~= "untrusted" and err ~= "restarted" and err ~= "worker stopped" then
        self:log("type highlighting failed: " .. err) -- validation reports worker problems to the user
      end
      return reply(nil, { data = {} })
    end
    local tokens = res.tokens or {}
    table.sort(tokens, function(a, b)
      return a[1] < b[1] or (a[1] == b[1] and a[2] < b[2])
    end)
    local data, prev_line, prev_col = {}, 0, 0
    for _, t in ipairs(tokens) do
      local line, col, length, type_index = t[1], t[2], t[3], TOKEN_INDEX[t[4]]
      if type_index then
        local delta_line = line - prev_line
        vim.list_extend(data, { delta_line, delta_line == 0 and col - prev_col or col, length, type_index, 0 })
        prev_line, prev_col = line, col
      end
    end
    reply(nil, { data = data })
  end)
end

-- --------------------------------------------------------------------------- --
-- LSP notification handlers
-- --------------------------------------------------------------------------- --

local notifications = {}

notifications["textDocument/didOpen"] = function(self, params)
  local td = params.textDocument
  local path = td.uri:match("^file:") and vim.uri_to_fname(td.uri) or nil
  self.docs[td.uri] = { text = td.text, version = td.version, path = path }
  self:validate(td.uri)
end

notifications["textDocument/didChange"] = function(self, params)
  local doc = self.docs[params.textDocument.uri]
  if not doc then
    return
  end
  local changes = params.contentChanges
  doc.text = changes[#changes].text -- full sync
  doc.version = params.textDocument.version
  if self.settings.validateOn ~= "save" then
    self:schedule_validation(params.textDocument.uri)
  end
end

notifications["textDocument/didSave"] = function(self, params)
  self:drop_timer(params.textDocument.uri)
  self:validate(params.textDocument.uri)
end

notifications["textDocument/didClose"] = function(self, params)
  local uri = params.textDocument.uri
  self:drop_timer(uri)
  self.docs[uri] = nil
  self:publish(uri, nil, {})
end

notifications.exit = function(self)
  self:terminate()
end

-- --------------------------------------------------------------------------- --
-- The RPC client object Neovim's LSP client talks to
-- --------------------------------------------------------------------------- --

function Server:request(method, params, callback, notify_reply_callback)
  local id = self.next_id
  self.next_id = id + 1
  local function reply(err, result)
    vim.schedule(function()
      if notify_reply_callback then
        notify_reply_callback(id)
      end
      callback(err, result)
    end)
  end
  local handler = handlers[method]
  if not handler then
    reply({ code = LSP_ERRORS.MethodNotFound, message = "pydantic-yaml: unsupported method " .. method })
  else
    local ok, err = pcall(handler, self, params, reply)
    if not ok then
      self:log(("%s failed: %s"):format(method, err))
      reply({ code = LSP_ERRORS.RequestFailed, message = tostring(err) })
    end
  end
  return true, id
end

function Server:notify(method, params)
  local handler = notifications[method]
  if handler then
    local ok, err = pcall(handler, self, params)
    if not ok then
      self:log(("%s failed: %s"):format(method, err))
    end
  end
  return true
end

function Server:terminate()
  if self.closing then
    return
  end
  self.closing = true
  self:release_waiting("restarted")
  for uri in pairs(self.timers) do
    self:drop_timer(uri)
  end
  if self.worker then
    self.worker:kill("stopped")
    self.worker = nil
  end
  if M.servers[self.root] == self then
    M.servers[self.root] = nil
  end
  vim.schedule(function()
    self.dispatchers.on_exit(0, 0)
  end)
end

--- The `cmd` for vim.lsp.start: a function that creates the server.
---@param root string
function M.cmd(root)
  return function(dispatchers)
    local server = Server.new(root, dispatchers)
    M.servers[root] = server
    return {
      request = function(...)
        return server:request(...)
      end,
      notify = function(...)
        return server:notify(...)
      end,
      is_closing = function()
        return server.closing
      end,
      terminate = function()
        server:terminate()
      end,
    }
  end
end

return M
