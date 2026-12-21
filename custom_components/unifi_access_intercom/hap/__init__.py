"""Native HomeKit doorbell on HAP-python (ADR 0004, ADR 0005).

Nothing in this package imports Home Assistant: the integration wires it up
in ``homekit.py``, and ``tools/homekit_doorbell.py`` runs the same code on
its own (for tests on a host whose HA ships an older HAP-python). Modules
here import each other relatively only, so the package also loads as a
top-level ``hap`` package.
"""
