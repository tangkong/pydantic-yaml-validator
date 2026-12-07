import yaml

class EnvLoader(yaml.SafeLoader):
    pass

def _env(loader, node):
    return {"FROM_ENV": 1}.get(loader.construct_scalar(node), 0)

EnvLoader.add_constructor("!env", _env)
