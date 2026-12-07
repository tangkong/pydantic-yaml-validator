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
npm run package                    # -> pydantic-yaml-validator-<version>.vsix
```

To try a build, run `code --install-extension pydantic-yaml-validator-<version>.vsix`, or press F5 in this folder to start an Extension Development Host.

The **CI** workflow runs the tests on every push and pull request and uploads the `.vsix` as a workflow artifact.

## One-time setup

1. **Placeholders.** Replace `your-publisher` and `your-org` in `package.json` (`publisher`, `repository`, `bugs`, `homepage`) and `README.md`. The release workflow refuses to run while `publisher` is `your-publisher`.
2. **Marketplace publisher.** At <https://marketplace.visualstudio.com/manage>, create a publisher whose ID matches `publisher` in `package.json`. The ID cannot be changed later.
3. **Trusted Publishing policy.** Under that publisher, open **Trusted Publishing**, choose **Create**, and set:
   - Repository owner: the GitHub org
   - Repository: `pydantic-yaml-validator`
   - Workflow: `release.yml`
   - Environment: `marketplace`

   For a private repository, the first publish has to run within 48 hours of creating the policy.
4. **GitHub environment.** In the repository settings, create an environment named `marketplace`. Add required reviewers if each publish should need approval, and limit it to tags matching `v*.*.*`.

No token or secret is stored. The publish job exchanges a GitHub OIDC token for a short-lived Marketplace credential (`vsce publish --oidc`).

## Releasing

1. Bump `version` in `package.json` (`major.minor.patch` only, because the Marketplace does not accept semver pre-release tags) and add an entry to `CHANGELOG.md`.
2. Commit, then tag and push: `git tag v1.1.0 && git push origin v1.1.0`.
3. The **Release** workflow:
   - checks that the tag matches `package.json`
   - runs the tests and packages the `.vsix`
   - publishes it to the Marketplace from the `marketplace` environment
   - attaches the same `.vsix` to a GitHub Release

Re-running a failed release is safe, because publishing uses `--skip-duplicate`.
