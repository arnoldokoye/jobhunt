from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "form_benchmark.py"


@pytest.mark.benchmark
def test_offline_application_forms():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], text=True, capture_output=True, check=False, timeout=240,
    )
    print(result.stdout)
    assert result.returncode == 0, result.stderr
    assert "TOTALS 22 fixtures |" in result.stdout
