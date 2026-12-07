from __future__ import annotations

import importlib
import re
from dataclasses import dataclass, field

NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,39}")
MODULE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")


class PluginError(Exception):
    pass


@dataclass
class Registry:
    reserved: frozenset = frozenset()
    commands: dict = field(default_factory=dict)
    routes: dict = field(default_factory=dict)
    route_permissions: dict = field(default_factory=dict)
    parsers: dict = field(default_factory=dict)
    bill_templates: dict = field(default_factory=dict)
    loaded: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    def add_command(self, name: str, handler, help: str = "") -> None:
        if not NAME_RE.fullmatch(name or "") or name in self.reserved:
            raise PluginError(f"bad or reserved command name {name!r}")
        if name in self.commands:
            raise PluginError(f"command {name!r} is already taken")
        self.commands[name] = (handler, help)

    def add_route(self, name: str, handler, *, permission: str | None = None) -> None:
        if not NAME_RE.fullmatch(name or ""):
            raise PluginError(f"bad route name {name!r}")
        if name in self.routes:
            raise PluginError(f"route {name!r} is already taken")
        self.routes[name] = handler
        self.route_permissions[name] = permission

    def add_parser(self, parser) -> None:
        name = getattr(parser, "name", None)
        if not NAME_RE.fullmatch(name or "") or name in self.reserved:
            raise PluginError(f"bad or reserved parser name {name!r}")
        if not isinstance(getattr(parser, "version", None), str):
            raise PluginError(f"parser {name!r} has no version string")
        for attr in ("detect", "parse"):
            if not callable(getattr(parser, attr, None)):
                raise PluginError(f"parser {name!r} has no {attr}()")
        if name in self.parsers:
            raise PluginError(f"parser {name!r} is already taken")
        self.parsers[name] = parser

    def add_bill_template(self, template) -> None:
        name = getattr(template, "name", None)
        if not NAME_RE.fullmatch(name or "") or name in self.reserved:
            raise PluginError(f"bad bill template name {name!r}")
        if not isinstance(getattr(template, "version", None), str):
            raise PluginError(f"bill template {name!r} has no version string")
        for attr in ("detect", "parse"):
            if not callable(getattr(template, attr, None)):
                raise PluginError(f"bill template {name!r} has no {attr}()")
        if name in self.bill_templates:
            raise PluginError(f"bill template {name!r} is already taken")
        self.bill_templates[name] = template

    def describe(self) -> dict:
        return {"loaded": list(self.loaded), "commands": sorted(self.commands), "routes": sorted(self.routes),
                "parsers": sorted(self.parsers), "bill_templates": sorted(self.bill_templates),
                "errors": list(self.errors)}


class _Scope:

    def __init__(self, registry: Registry):
        self._registry = registry
        self.commands: dict = {}
        self.routes: dict = {}
        self.route_permissions: dict = {}
        self.parsers: dict = {}
        self.bill_templates: dict = {}

    def add_command(self, name: str, handler, help: str = "") -> None:
        probe = Registry(reserved=self._registry.reserved, commands={**self._registry.commands, **self.commands})
        probe.add_command(name, handler, help)
        self.commands[name] = (handler, help)

    def add_route(self, name: str, handler, *, permission: str | None = None) -> None:
        probe = Registry(routes={**self._registry.routes, **self.routes})
        probe.add_route(name, handler, permission=permission)
        self.routes[name] = handler
        self.route_permissions[name] = permission

    def add_parser(self, parser) -> None:
        probe = Registry(parsers={**self._registry.parsers, **self.parsers})
        probe.add_parser(parser)
        self.parsers[parser.name] = parser

    def add_bill_template(self, template) -> None:
        probe = Registry(bill_templates={**self._registry.bill_templates, **self.bill_templates})
        probe.add_bill_template(template)
        self.bill_templates[template.name] = template


def load(spec: str | None, reserved=()) -> Registry:
    registry = Registry(reserved=frozenset(reserved))
    for raw in (spec or "").split(","):
        name = raw.strip()
        if not name:
            continue
        try:
            if not MODULE_RE.fullmatch(name):
                raise PluginError("not a module name")
            module = importlib.import_module(name)
            register = getattr(module, "register", None)
            if not callable(register):
                raise PluginError("no register(registry) function")
            scope = _Scope(registry)
            register(scope)
            registry.commands.update(scope.commands)
            registry.routes.update(scope.routes)
            registry.route_permissions.update(scope.route_permissions)
            registry.parsers.update(scope.parsers)
            registry.bill_templates.update(scope.bill_templates)
            registry.loaded.append(name)
        except (Exception, SystemExit) as e:  # noqa: BLE001
            registry.errors.append(f"{name}: {type(e).__name__}: {str(e)[:120]}")
    return registry


class View:

    def __init__(self, hub):
        self._hub = hub

    def data(self) -> dict:
        return self._hub.data()
