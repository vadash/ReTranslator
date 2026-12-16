from importlib.resources import files
from importlib.resources.abc import Traversable


def get_package_resource(*parts: str) -> Traversable:
    return files("retranslator").joinpath(*parts)
