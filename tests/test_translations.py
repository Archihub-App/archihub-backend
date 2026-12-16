"""Every message the backend shows has a text in Spanish and in English.

A message id is written in English in the code, so Spanish needs an entry for
each one. The bundled plugins and the settings documents are written in Spanish,
so there English needs the entry.
"""

from __future__ import annotations

import ast
import gettext
from pathlib import Path

import pytest

from archihub.core import permissions
from archihub.plugins.framework.base import TRANSLATABLE_KEYS

ROOT = Path(__file__).resolve().parents[1]
CATALOGUES = ROOT / "archihub" / "translations"

BUNDLED_PLUGINS = (
    "filesProcessing",
    "inventoryMaker",
    "liquidText",
    "massiveUpdater",
    "scheduleSystemTasks",
)

#: Names that read the same in both languages.
SAME_IN_BOTH = {"PDF", "DOC", "TXT"}

#: Read by programs that call the API, not shown in the interface.
PROTOCOL_MODULES = {"archihub/core/security/tokens.py"}


def _catalogue(locale: str) -> gettext.GNUTranslations:
    return gettext.translation("messages", CATALOGUES, languages=[locale])


def _has_entry(catalogue: gettext.GNUTranslations, message: str) -> bool:
    return bool(catalogue._catalog.get(message))


def _sources() -> list[Path]:
    plugins = ROOT / "archihub" / "plugins"
    bundled = {"framework", *BUNDLED_PLUGINS}
    return [
        path
        for path in sorted((ROOT / "archihub").rglob("*.py"))
        if "tests" not in path.parts
        and (plugins not in path.parents or path.relative_to(plugins).parts[0] in bundled)
    ]


def _message_ids(tree: ast.Module) -> list[tuple[int, str]]:
    """Literals given to ``_()``, and the ``MSG_*`` constants given to it later."""
    found = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("_", "gettext")
            and node.args
            and isinstance(node.args[0], ast.Constant)
        ):
            found.append((node.lineno, node.args[0].value))
        elif (
            isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id.startswith("MSG_")
            and isinstance(node.value, ast.Constant)
        ):
            found.append((node.lineno, node.value.value))
    return found


def test_every_message_has_a_spanish_text():
    spanish = _catalogue("es_ES")
    missing = [
        f"{path.relative_to(ROOT)}:{line} {message!r}"
        for path in _sources()
        if str(path.relative_to(ROOT)) not in PROTOCOL_MODULES
        for line, message in _message_ids(ast.parse(path.read_text(encoding="utf-8")))
        if not _has_entry(spanish, message)
    ]
    assert missing == []


def test_no_answer_is_a_fixed_text():
    """A ``msg`` or ``error`` somebody reads goes through ``_()``.

    The test-control routes answer a test runner, never a person.
    """
    fixed = [
        f"{path.relative_to(ROOT)}:{value.lineno} {ast.unparse(value)}"
        for path in _sources()
        if "test_control" not in path.name and "testcontrol" not in path.name
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values)
        if isinstance(key, ast.Constant)
        and key.value in ("msg", "error")
        and (
            isinstance(value, ast.JoinedStr)
            or (isinstance(value, ast.Constant) and " " in str(value.value))
        )
    ]
    assert fixed == []


def test_every_permission_point_has_a_spanish_text():
    spanish = _catalogue("es_ES")
    texts = [
        text
        for point in permissions.POINTS.values()
        for text in (point.description, point.builtin_rule)
        if text
    ]
    assert texts
    assert [text for text in texts if not _has_entry(spanish, text)] == []


def _display_strings(value, key=None):
    if isinstance(value, dict):
        for name, item in value.items():
            yield from _display_strings(item, name)
    elif isinstance(value, list):
        for item in value:
            yield from _display_strings(item, key)
    elif isinstance(value, str) and value and key in TRANSLATABLE_KEYS:
        yield value


@pytest.mark.parametrize("slug", BUNDLED_PLUGINS)
def test_a_bundled_plugin_is_shown_in_english(slug):
    from archihub.plugins.framework.mounting import build_plugin

    english = _catalogue("en")
    texts = set(_display_strings(build_plugin(slug).info)) - SAME_IN_BOTH
    assert texts
    assert [text for text in sorted(texts) if not _has_entry(english, text)] == []


def test_the_default_settings_are_shown_in_english():
    from archihub.api.system import default_settings
    from archihub.api.system.i18n import SETTINGS_ES_TO_EN

    documents = [
        item
        for value in vars(default_settings).values()
        if isinstance(value, list)
        for item in value
        if isinstance(item, dict) and "name" in item and "label" in item and "data" in item
    ]
    assert documents

    shown = set()
    for document in documents:
        shown.update(filter(None, (document.get("label"), document.get("description"))))
        for field in document["data"] if isinstance(document["data"], list) else []:
            if isinstance(field, dict):
                shown.update(
                    field[name]
                    for name in ("label", "instructions", "btn_label")
                    if field.get(name)
                )
    assert [text for text in sorted(shown) if text not in SETTINGS_ES_TO_EN] == []


@pytest.mark.parametrize("locale", ["es_ES", "en"])
def test_the_compiled_catalogue_matches_its_source(locale):
    """gettext reads the ``.mo``: an entry that was not compiled is not shown."""
    pofile = pytest.importorskip("babel.messages.pofile")

    folder = CATALOGUES / locale / "LC_MESSAGES"
    with (folder / "messages.po").open("rb") as handle:
        source = {
            message.id: message.string
            for message in pofile.read_po(handle)
            if message.id and isinstance(message.id, str) and message.string and not message.fuzzy
        }
    compiled = _catalogue(locale)._catalog
    assert {key: compiled.get(key) for key in source} == source
