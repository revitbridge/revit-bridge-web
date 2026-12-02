import subprocess
import sys

from backend import models_file, roles
from backend.harness import names
from backend.harness.spec import REGISTRY


def test_registry_names_are_accepted_by_the_models_file(tmp_path):
    assert tuple(REGISTRY) == names.ALL_ROLES == models_file.ALL_ROLES == (
        "analyst", "planner", "supervisor", "optimizer", "reviewer", "scout", "looker")
    assert tuple(spec.name for spec in REGISTRY.values()) == tuple(REGISTRY)
    assert names.CHAT_ROLES == models_file.ROLES == roles.ROLES == ("analyst", "planner", "supervisor")
    assert tuple(spec.name for spec in REGISTRY.values()
                 if spec.package_role is not None and spec.name not in names.EXTRA_ROLES) == names.CHAT_ROLES
    for spec in REGISTRY.values():
        assert spec.inherits == names.INHERITS.get(spec.name)
    mapping = dict.fromkeys(REGISTRY, "main")
    entry = {"base_url": "https://example.org", "model": "test", "api_key_env": "MODEL_KEY"}
    parsed = models_file.parse_models({"models": {"main": entry}, "roles": mapping}, tmp_path / "models.yml")
    assert parsed.roles == mapping


def test_importing_models_file_does_not_load_the_api():
    script = """
import sys
import backend.models_file

loaded = [name for name in sys.modules if name == 'backend.api' or name.startswith('backend.api.')]
assert not loaded, loaded
"""
    subprocess.run([sys.executable, "-c", script], check=True)


def test_registry_tools_match_the_chat_routes():
    assert {name: spec.tools for name, spec in REGISTRY.items()} == {
        "analyst": (),
        "planner": roles.ROUTE_TOOLS,
        "supervisor": roles.SUPERVISOR_TOOLS,
        "optimizer": (),
        "reviewer": (),
        "scout": roles.SCOUT_TOOLS,
        "looker": (),
    }
