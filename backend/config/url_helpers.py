"""Helpers de routage API garantissant une déclaration unique (avec ou sans barre finale)."""
from functools import wraps
import re
from django.urls import include, re_path

_PARAM_PATTERN = re.compile(r"<(?:(?P<conv>str|int|slug|uuid):)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)>")

_CONVERTER_REGEX = {
    "str": r"[^/]+",
    "int": r"[0-9]+",
    "slug": r"[-a-zA-Z0-9_]+",
    "uuid": r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
}


def _compile_route(route: str) -> tuple[str, list[str]]:
    cleaned = route.strip("/")
    if not cleaned:
        return r"^/?$", []
    parts = []
    int_params: list[str] = []
    last = 0
    for match in _PARAM_PATTERN.finditer(cleaned):
        parts.append(re.escape(cleaned[last:match.start()]))
        conv = match.group("conv") or "str"
        name = match.group("name")
        if conv == "int":
            int_params.append(name)
        parts.append(f"(?P<{name}>{_CONVERTER_REGEX[conv]})")
        last = match.end()
    parts.append(re.escape(cleaned[last:]))
    return "^" + "".join(parts) + r"/?$", int_params


def api_path(route: str, view, *, name: str | None = None):
    """Déclare une route API unique acceptant optionnellement une barre oblique finale."""
    regex, int_params = _compile_route(route)
    target_view = view
    if int_params:
        @wraps(view)
        def _typed_view(request, *args, **kwargs):
            for param in int_params:
                if param in kwargs and isinstance(kwargs[param], str):
                    kwargs[param] = int(kwargs[param])
            return view(request, *args, **kwargs)
        target_view = _typed_view
    return re_path(regex, target_view, name=name)


def api_include(prefix: str, module_path: str):
    """Inclut un sous-routeur API sur un préfixe unique, avec ou sans barre finale."""
    cleaned = prefix.strip("/")
    if not cleaned:
        return re_path(r"^", include(module_path))
    return re_path(rf"^{re.escape(cleaned)}(?:/|$)", include(module_path))
