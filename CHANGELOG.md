# Changelog

## Unreleased

- Neovim plugin (`lua/`, `plugin/`, `doc/`): diagnostics, hover, go to definition, completion and type highlighting through an in-process language server that uses the same worker and settings as the VS Code extension.

## 1.0.0

- First release on the Visual Studio Marketplace.
- Validate YAML files against Pydantic models in your own Python environment, running every field and model validator.
- Color values by the type their model field declares, hover type hints, go to the field's definition, and complete keys and values from the model.
- pixi activation and `pydanticYaml.env` for the validation worker's environment.
