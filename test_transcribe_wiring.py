"""The poller resolves a transcribe script and builds a uv command around it. That command
broke on Linux while every direct invocation of the script kept working: the caller injected
Apple-only deps and passed no engine flag. This runs the resolved command for real, so a
mismatch between poller and script fails here instead of in production.

    uv run --with python-dotenv --with pyyaml python3 test_transcribe_wiring.py
"""
import subprocess
import sys

from poller import transcribe_script


def test_resolved_command_runs():
    script, deps = transcribe_script()
    if script is None or not script.exists():
        print("SKIP: no transcribe script on this machine")
        return

    # Same shape as poller.py builds it — a script with its own PEP 723 header must be uv's
    # target, otherwise uv never reads the header and the deps it declares go uninstalled.
    runner = ["uv", "run", "--quiet", *deps, "python3"] if deps else ["uv", "run", "--quiet"]
    r = subprocess.run([*runner, str(script), "--selftest"], capture_output=True, text=True)

    assert r.returncode == 0, f"poller's transcribe command fails here:\n{r.stderr}"
    assert "selftest OK" in r.stdout, r.stdout
    print(r.stdout.strip())


if __name__ == "__main__":
    test_resolved_command_runs()
    print("ok")
    sys.exit(0)
