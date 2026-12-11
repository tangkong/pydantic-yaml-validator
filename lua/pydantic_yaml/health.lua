-- :checkhealth pydantic_yaml

local M = {}

function M.check()
  local health = vim.health
  local config = require("pydantic_yaml.config")
  local env = require("pydantic_yaml.env")
  local server = require("pydantic_yaml.server")
  local trust = require("pydantic_yaml.trust")

  health.start("pydantic-yaml")
  if vim.fn.has("nvim-0.10") == 1 then
    health.ok("Neovim " .. tostring(vim.version()))
  else
    health.error("Neovim 0.10 or newer is required")
  end
  if vim.fn.filereadable(server.WORKER_SCRIPT) == 1 then
    health.ok("worker script: " .. server.WORKER_SCRIPT)
  else
    health.error("worker script not found: " .. server.WORKER_SCRIPT, {
      "Install the whole repository as the plugin; it needs python/pydantic_yaml_worker.py.",
    })
  end

  local name = vim.api.nvim_buf_get_name(0)
  local root = config.root_for(name ~= "" and name or (vim.fn.getcwd() .. "/x"))
  health.start("pydantic-yaml: project " .. root)
  local settings, file = config.project_settings(root)
  health.info("settings: " .. (file or "setup() only (no .vscode/settings.json)"))
  local n = #require("pydantic_yaml.util").model_glob_pairs(settings.models)
  health.info(("%d model glob binding(s); files can also use '# pydantic-model:' comments"):format(n))

  local python, source = env.resolve_python(root, settings)
  if vim.fn.executable(python) ~= 1 then
    health.error(("python not found: %s (from %s)"):format(python, source), {
      "Set setup({ python = ... }) or `pydanticYaml.pythonPath`, or activate a virtualenv.",
    })
    return
  end
  health.ok(("python: %s (from %s)"):format(python, source))

  if not trust.is_trusted(root) then
    health.warn("project not trusted yet, so its Python environment was not checked", {
      "Open a YAML file in it to be asked, or run :PydanticYaml trust.",
    })
    return
  end
  local res = vim.system({ python, "-I", "-c", "import pydantic, yaml; print(pydantic.VERSION, yaml.__version__)" }, {
    text = true,
  }):wait(30000)
  if res.code == 0 then
    local pyd, yml = vim.trim(res.stdout):match("^(%S+)%s+(%S+)")
    health.ok(("pydantic %s, PyYAML %s"):format(pyd, yml))
  else
    health.error("pydantic or PyYAML is missing from this interpreter", {
      vim.trim(res.stderr or ""),
      ("Install them into the environment: %s -m pip install pydantic pyyaml"):format(python),
    })
  end
end

return M
