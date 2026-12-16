"""Naming conventions for Launchpad-tracked projects.

The dashboard stores Launchpad bugs under a project row named
``"{base} (launchpad)"`` (e.g. ``"snapcraft (launchpad)"``), while its URLs
use the slug ``"{base}-launchpad"``. These helpers are the single source of
truth for converting between the two forms and for the bare Launchpad
project name, so the mapping is not re-derived — and re-broken — at each
call site (routes, app URL builders, and the issue-link repository all need
it).
"""

_DB_SUFFIX = " (launchpad)"
_SLUG_SUFFIX = "-launchpad"


def is_launchpad_db_name(name: str) -> bool:
    """Return whether *name* is a Launchpad project's database name.

    Args:
        name: A project name to test.

    Returns:
        True if *name* ends with the ``" (launchpad)"`` database suffix.

    """
    return name.endswith(_DB_SUFFIX)


def is_launchpad_slug(slug: str) -> bool:
    """Return whether *slug* is a Launchpad project's URL slug.

    Args:
        slug: A URL slug to test.

    Returns:
        True if *slug* ends with the ``"-launchpad"`` slug suffix.

    """
    return slug.endswith(_SLUG_SUFFIX)


def launchpad_db_name(slug: str) -> str:
    """Map a URL slug to the database project name.

    Args:
        slug: A ``"{base}-launchpad"`` URL slug.

    Returns:
        The ``"{base} (launchpad)"`` database name.

    """
    return slug[: -len(_SLUG_SUFFIX)] + _DB_SUFFIX


def launchpad_slug(name: str) -> str:
    """Map the database project name to a URL slug.

    Args:
        name: A ``"{base} (launchpad)"`` database name.

    Returns:
        The ``"{base}-launchpad"`` URL slug.

    """
    return name[: -len(_DB_SUFFIX)] + _SLUG_SUFFIX


def launchpad_base_name(name: str) -> str:
    """Return the bare Launchpad project name from either form.

    Args:
        name: ``"{base} (launchpad)"`` or ``"{base}-launchpad"``, or any
            other project name (returned unchanged).

    Returns:
        The base project name (e.g. ``"snapcraft"``).

    """
    if is_launchpad_db_name(name):
        return name[: -len(_DB_SUFFIX)]
    if is_launchpad_slug(name):
        return name[: -len(_SLUG_SUFFIX)]
    return name
