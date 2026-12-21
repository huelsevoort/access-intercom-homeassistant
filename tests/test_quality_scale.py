"""The quality scale file covers every rule up to Platinum, none left to do."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from homeassistant.util.yaml import load_yaml_dict

INTEGRATION = Path(__file__).parents[1] / "custom_components" / "unifi_access_intercom"

# https://developers.home-assistant.io/docs/core/integration-quality-scale/checklist
RULES = {
    # Bronze
    "action-setup",
    "appropriate-polling",
    "brands",
    "common-modules",
    "config-flow",
    "config-flow-test-coverage",
    "dependency-transparency",
    "docs-actions",
    "docs-conditions",
    "docs-high-level-description",
    "docs-installation-instructions",
    "docs-removal-instructions",
    "docs-triggers",
    "entity-event-setup",
    "entity-unique-id",
    "has-entity-name",
    "runtime-data",
    "test-before-configure",
    "test-before-setup",
    "unique-config-entry",
    # Silver
    "action-exceptions",
    "config-entry-unloading",
    "docs-configuration-parameters",
    "docs-installation-parameters",
    "entity-unavailable",
    "integration-owner",
    "log-when-unavailable",
    "parallel-updates",
    "reauthentication-flow",
    "test-coverage",
    # Gold
    "devices",
    "diagnostics",
    "discovery",
    "discovery-update-info",
    "docs-data-update",
    "docs-examples",
    "docs-known-limitations",
    "docs-supported-devices",
    "docs-supported-functions",
    "docs-troubleshooting",
    "docs-use-cases",
    "dynamic-devices",
    "entity-category",
    "entity-device-class",
    "entity-disabled-by-default",
    "entity-translations",
    "exception-translations",
    "icon-translations",
    "reconfiguration-flow",
    "repair-issues",
    "stale-devices",
    # Platinum
    "async-dependency",
    "inject-websession",
    "strict-typing",
}

# README sections the docs-* rules point at.
DOC_SECTIONS = (
    "## Installation (HACS)",
    "## Removal",
    "## Supported devices",
    "## Data updates",
    "## Use cases",
    "## Examples",
    "## Known limitations",
    "## Troubleshooting",
)


def _rules() -> dict[str, Any]:
    return dict(load_yaml_dict(INTEGRATION / "quality_scale.yaml")["rules"])


def test_every_rule_is_done_or_exempt_with_a_reason() -> None:
    rules = _rules()
    assert set(rules) == RULES
    for name, rule in rules.items():
        if isinstance(rule, str):
            assert rule == "done", name
        else:
            assert rule["status"] in {"done", "exempt"}, name
            assert rule["comment"].strip(), name


def test_brand_images_ship_with_the_integration() -> None:
    for name in ("icon.png", "icon@2x.png", "dark_icon.png", "dark_icon@2x.png"):
        assert (INTEGRATION / "brand" / name).is_file(), name


def test_parallel_updates_on_every_platform() -> None:
    for module in INTEGRATION.glob("*.py"):
        text = module.read_text()
        if "async_setup_entry(" in text and "AddConfigEntryEntitiesCallback" in text:
            assert "PARALLEL_UPDATES = " in text, module.name


def test_readme_has_the_documentation_sections() -> None:
    readme = (INTEGRATION.parents[1] / "README.md").read_text()
    for section in DOC_SECTIONS:
        assert section in readme, section
