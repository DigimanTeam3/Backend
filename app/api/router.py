"""API router with auto-mount slots for the domain route modules.

`health` is always mounted. Each name in `OPTIONAL_ROUTE_MODULES` is mounted when
`app/api/routes/<name>.py` exists and exposes a module-level `router`, so domain
workers add their file and never edit this one.

A module is skipped only when the module itself is absent. A module that exists
but fails to import, or has no `router`, raises at startup: a broken domain must
not silently vanish from the API.
"""

import importlib
from collections.abc import Iterable

from fastapi import APIRouter

from app.api.routes import health

OPTIONAL_ROUTE_MODULES: tuple[str, ...] = (
    "auth",
    "events",
    "favorites",
    "companions",
    "companion_comments",
    "companion_chat",
    "participations",
    "missions",
    "uploads",
    "rewards",
    "concierge",
)


def mount_optional_routers(
    router: APIRouter,
    package: str = "app.api.routes",
    modules: Iterable[str] = OPTIONAL_ROUTE_MODULES,
) -> list[str]:
    """Include `<package>.<name>.router` for every module that exists; return the mounted names.

    No prefix is added: each module declares its own full paths (companions serves
    both `/events/{eventId}/companions` and `/companions/{postId}`).
    """
    mounted: list[str] = []
    for name in modules:
        module_path = f"{package}.{name}"
        try:
            module = importlib.import_module(module_path)
        except ModuleNotFoundError as exc:
            if exc.name == module_path:
                continue  # this domain has not been added yet
            raise  # a dependency missing inside an existing module
        sub_router = getattr(module, "router", None)
        if not isinstance(sub_router, APIRouter):
            raise RuntimeError(
                f"{module_path} must expose a module-level `router = APIRouter(...)`"
            )
        router.include_router(sub_router)
        mounted.append(name)
    return mounted


api_router = APIRouter()
api_router.include_router(health.router)

# Names of the optional domain modules that were found and mounted at import time.
MOUNTED_OPTIONAL_ROUTES: list[str] = mount_optional_routers(api_router)
