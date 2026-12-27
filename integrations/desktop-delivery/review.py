"""Offline AuraX plan setup and review. Does not connect to MCP or create tasks."""

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent / "operator_src"))
    from research_plan import main

    main()
