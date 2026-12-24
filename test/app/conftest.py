"""Make the ``scripts.<module>`` imports used by app/ resolve under pytest.

test/scripts/ is a regular package, so it shadows the repo's scripts/ namespace
package. Alias the bare modules (scripts/ is on pytest's pythonpath) instead of
extending the package path, which would load every script twice.
"""

import importlib
import sys

for _name in ("keepass", "portal_config", "repair_memory_files", "service_manager"):
    sys.modules.setdefault(f"scripts.{_name}", importlib.import_module(_name))
