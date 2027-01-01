"""A key in the shell that starts the suite does not reach the log of a failing test."""
import os
import subprocess
import sys

from conftest import _KEPT_NAMES, HERMES_AGENT_REPO, REPO_ROOT

FAILING = """
import os


def test_prints_its_environment():
    env = dict(os.environ)
    print(env)
    assert env == {}
"""


def test_a_failing_test_cannot_print_a_key_from_the_shell(tmp_path):
    failing = tmp_path / "test_failing.py"
    failing.write_text(FAILING, encoding="utf-8")
    # Not the whole os.environ: if the conftest stops removing keys, this test fails and prints the log itself.
    shell = {name: os.environ[name] for name in _KEPT_NAMES if name in os.environ}
    shell.update(HERMES_AGENT_REPO=str(HERMES_AGENT_REPO), PYTHONPATH=str(REPO_ROOT))
    shell.update(dict.fromkeys(("DEMO_SECRET_KEY", "PYTHON_SECRET_KEY", "PYTEST_SECRET_KEY", "LC_SECRET_KEY"), "made-up-value"))
    log = subprocess.run([sys.executable, "-m", "pytest", "-p", "conftest", "-p", "no:cacheprovider", "-vv", str(failing)],
                         cwd=tmp_path, env=shell, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    assert "1 failed" in log and "'PATH'" in log, log
    assert "made-up-value" not in log
