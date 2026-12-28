"""A pytest plugin: writes down where the PR's changed modules were imported from.

If the project was installed as a copy (`pip install .`, not `-e`), the tests run that copy, and
taking the change out of the checkout changes nothing. Every test would still pass, and the check
would blame tests that are fine. So each pytest process (with pytest-xdist there are several)
writes {"used": [changed files imported from the checkout], "copies": [other files that could be
imported in their place]}.
"""

import json
import os
import sys

SOURCES_VAR = "TESTPROOF_SOURCES"  # the changed .py files, as a JSON list of paths from the root
FOLDER_VAR = "TESTPROOF_IMPORTS"  # the folder to write to


def import_paths(repo, path):
    """Where a file could be under a folder of sys.path: src/pkg/a.py is also pkg/a.py. A package
    is never cut in half, or pkg/types.py would be mistaken for the standard library's types.py."""
    parts = path.split("/")
    paths = [path]
    for i in range(1, len(parts)):
        if os.path.exists(os.path.join(repo, *parts[:i], "__init__.py")):
            break
        paths.append("/".join(parts[i:]))
    return paths


def find_imports(repo, sources):
    # Read from __dict__: asking a lazy module for an attribute can import something.
    files = {name: getattr(m, "__dict__", {}).get("__file__") for name, m in sys.modules.items()}
    loaded = {name: os.path.realpath(file) for name, file in files.items() if isinstance(file, str)}
    used = []
    copies = set()
    for source in sources:
        own = os.path.realpath(os.path.join(repo, source))
        if own in loaded.values():
            used.append(source)
        for path in import_paths(repo, source):
            name = path[: -len(".py")].replace("/", ".")
            if name.endswith(".__init__"):
                name = name[: -len(".__init__")]
            # Not only what this process imported: a test may start the installed command.
            places = [os.path.realpath(os.path.join(repo, entry, path)) for entry in sys.path]
            found = {place for place in places if os.path.isfile(place)}
            if name in loaded:
                found.add(loaded[name])
            copies |= found - {own}
    return {"used": used, "copies": sorted(copies)}


class ImportsReport:
    def __init__(self):
        self.repo = os.getcwd()

    def pytest_sessionfinish(self):
        report = find_imports(self.repo, json.loads(os.environ[SOURCES_VAR]))
        file = os.path.join(os.environ[FOLDER_VAR], f"{os.getpid()}.json")
        with open(file, "w", encoding="utf-8") as out:
            json.dump(report, out)


def pytest_configure(config):
    if os.environ.get(FOLDER_VAR):
        config.pluginmanager.register(ImportsReport(), "testproof-imports-report")
