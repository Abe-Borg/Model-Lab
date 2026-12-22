import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# The real files. Tests that change something use the copy below.
BENCHMARK_FOLDER = ROOT / "benchmarks" / "pdf-rotation"
EXPERIMENT_FILE = ROOT / "experiments" / "low-vs-medium.toml"


@pytest.fixture
def copied(tmp_path):
    """A folder with a copy of the benchmark and the experiment."""
    shutil.copytree(BENCHMARK_FOLDER, tmp_path / "benchmarks" / BENCHMARK_FOLDER.name)
    (tmp_path / "experiments").mkdir()
    shutil.copyfile(EXPERIMENT_FILE, tmp_path / "experiments" / EXPERIMENT_FILE.name)
    return tmp_path
