# Contributing

## Development

Needs Node 22+ and a Python with `pydantic` and `PyYAML`.

```bash
npm ci && npm run compile
python -I test/test_worker.py      # validation engine
python -I test/test_check.py       # CLI checker: discovery, globs, JSONC, annotations, exit codes
node test/client.test.js           # extension <-> worker protocol, timeouts, crashes
node test/env.test.js              # pixi activation and env (stub pixi)
node test/extension.smoke.js       # extension wiring against a fake vscode API
npm test                           # all of the above
lua test/nvim/test_util.lua        # Neovim plugin: globs, JSONC, bindings (plain Lua 5.1+)
test/nvim/run.sh "$(which python)" # Neovim plugin end to end in headless Neovim (needs nvim 0.10+)
npm run package                    # -> pydantic-yaml-validator-<version>.vsix
```

To try the Neovim plugin from a checkout, add this folder to the runtime path, for example `vim.opt.rtp:prepend("/path/to/pydantic-yaml-validator")` in your config, or `dir = "/path/to/..."` in a lazy.nvim spec.

To try a build, run `code --install-extension pydantic-yaml-validator-<version>.vsix`, or press F5 in this folder to start an Extension Development Host.

The **CI** workflow runs the tests on every push and pull request and uploads the `.vsix` as a workflow artifact.

## Releasing

1. Bump `version` in `package.json` (`major.minor.patch` only, because the Marketplace does not accept semver pre-release tags) and add an entry to `CHANGELOG.md`.
2. Commit, then tag and push: `git tag v1.1.0 && git push origin v1.1.0`.
3. The **Release** workflow:
   - checks that the tag matches `package.json`
   - runs the tests and packages the `.vsix`
   - publishes it to the Marketplace from the `marketplace` environment
   - attaches the same `.vsix` to a GitHub Release

Re-running a failed release is safe, because publishing uses `--skip-duplicate`.
