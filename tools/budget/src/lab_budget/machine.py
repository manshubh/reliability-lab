"""What the lab ran on, and as which run. A fact this machine can't tell is None."""

import os
import platform
import subprocess
from pathlib import Path
from typing import Any

from lab_budget import lab

_DMI = Path("/sys/class/dmi/id")
_CLOUDS = {"Microsoft Corporation": "Azure", "Amazon EC2": "AWS"}


def run() -> dict[str, Any]:
    """The code that was measured, and where the run can be looked up."""
    in_github = os.environ.get("GITHUB_ACTIONS") == "true"
    return {
        "commit": lab.output("git", "rev-parse", "HEAD").strip(),
        "dirty": bool(lab.output("git", "status", "--porcelain").strip()),
        "environment": "ci" if in_github else "local",
        "url": "{GITHUB_SERVER_URL}/{GITHUB_REPOSITORY}/actions/runs/{GITHUB_RUN_ID}"
        "/attempts/{GITHUB_RUN_ATTEMPT}".format_map(os.environ)
        if in_github
        else None,
    }


def machine() -> dict[str, Any]:
    docker = lab.docker_info()
    runner = [os.environ.get(name) for name in ("ImageOS", "ImageVersion")]
    return {
        "os": _os_name(),
        # As Docker sees them: on macOS, those of its VM, not of the Mac.
        "docker_os": docker["OperatingSystem"],
        "architecture": docker["Architecture"],
        "cpus": docker["NCPU"],
        "memory_bytes": docker["MemTotal"],
        "cpu_model": _cpu_model(),
        "cloud": _CLOUDS.get(_dmi("sys_vendor") or ""),
        "product_name": _dmi("product_name"),
        "runner_image": " ".join(filter(None, runner)) or None,
        "docker_version": docker["ServerVersion"],
        "kernel": docker["KernelVersion"],
    }


def _os_name() -> str | None:
    if platform.system() == "Darwin":
        return f"macOS {platform.mac_ver()[0]}"
    try:
        return platform.freedesktop_os_release()["PRETTY_NAME"]
    except OSError, KeyError:
        return None


def _cpu_model() -> str | None:
    if platform.system() == "Darwin":
        return (_command("sysctl", "-n", "machdep.cpu.brand_string") or "").strip() or None
    # Not /proc/cpuinfo, which has no model name on arm64.
    for line in (_command("lscpu") or "").splitlines():
        if line.startswith("Model name:"):
            model = line.partition(":")[2].strip()
            # What lscpu prints for an arm64 core it doesn't know.
            return None if model == "-" else model
    return None


def _command(*command: str) -> str | None:
    # In English, whatever language this machine speaks.
    environment = {**os.environ, "LC_ALL": "C"}
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=10, env=environment)
    except OSError, subprocess.TimeoutExpired:
        return None
    return done.stdout if done.returncode == 0 else None


def _dmi(name: str) -> str | None:
    """What the machine's firmware says about it. macOS has no such files."""
    try:
        return (_DMI / name).read_text().strip() or None
    except OSError:
        return None
