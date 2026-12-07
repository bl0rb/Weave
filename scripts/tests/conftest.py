import os
import shutil
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def pytest_configure(config: pytest.Config) -> None:
    # The chart tests skip themselves without helm -- fine on a
    # developer machine, but in CI a missing helm would turn every chart
    # check into a silent skip. There it is a broken pipeline, not a skip.
    if os.environ.get("CI") and shutil.which("helm") is None:
        raise pytest.UsageError("CI ist gesetzt, aber helm fehlt im PATH: die Helm-Tests in scripts/tests wuerden still uebersprungen. Helm vor diesem Schritt installieren.")
