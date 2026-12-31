"""Supply the current route to the shared primary-navigation component."""

from chirp import Request


def context(request: Request) -> dict[str, str]:
    return {"current_path": request.path}
