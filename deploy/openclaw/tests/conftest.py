import sys
from pathlib import Path

# The deployment scripts are standalone entry points on the Gateway host.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
