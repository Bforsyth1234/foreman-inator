"""``db/store.py`` is the public entry point of the split store: every public name of the
modules it re-exports must stay importable from it and listed in its ``__all__``."""

from __future__ import annotations

import types

from foreman_inator.db import enums, rows, schema, store


def _public(module) -> set[str]:
    return {
        name
        for name, value in vars(module).items()
        if not name.startswith("_")
        and not isinstance(value, types.ModuleType)
        and getattr(value, "__module__", module.__name__) == module.__name__
    }


def test_every_public_row_enum_and_schema_name_is_exported_from_store():
    missing = {
        f"{module.__name__}.{name}"
        for module in (enums, rows, schema)
        for name in _public(module)
        if name not in store.__all__ or getattr(store, name, None) is not getattr(module, name)
    }
    assert missing == set()


def test_all_names_resolve():
    assert [name for name in store.__all__ if not hasattr(store, name)] == []
