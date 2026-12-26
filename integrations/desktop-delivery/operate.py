"""Standalone desktop delivery integration. Nothing runs on import."""

import os
import platform
import sys
import unittest
from pathlib import Path

if __name__ == "__main__":
    root = Path(__file__).resolve().parent / "operator_src"
    sys.path.insert(0, str(root))
    if sys.argv[1:] == ["test"]:
        os.environ.pop("AP_DESKTOP_DELIVERY_CONFIG", None)
        tests = root.parent / "tests"
        sys.path.insert(0, str(tests))
        platform.uname()
        from offline_checks import offline

        sys.addaudithook(offline)
        suite = unittest.defaultTestLoader.discover(str(tests), pattern="test_*.py")
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        sys.exit(0 if result.wasSuccessful() and result.testsRun else 1)
    from operations import main

    main()
