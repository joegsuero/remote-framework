"""The load benchmark still runs: numbers in the docs come from it, and a script
nobody runs breaks without anybody seeing."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_quick_benchmark_runs_and_measures_every_path(tmp_path):
    done = subprocess.run([sys.executable, str(ROOT / 'benchmarks' / 'load.py'), '--quick'],
                          cwd=tmp_path, capture_output=True, text=True, timeout=180,
                          env={'PATH': '', 'PYTHONPATH': str(ROOT)})
    assert done.returncode == 0, done.stderr[-3000:]
    rows = [line for line in done.stdout.splitlines() if line.startswith('| ')]
    paths = {row.split('|')[1].strip() for row in rows[1:]}
    assert {'handler.get (no network)', 'HTTP get', 'HTTP get, signed',
            'HTTP list, 50 records'} <= paths
