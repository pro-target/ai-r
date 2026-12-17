"""Hard search deadline for CLI and MCP calls, including blocked file I/O."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

DEFAULT_TIMEOUT = 120.0


def timed_search(timeout_seconds: float, **kwargs: Any) -> dict[str, Any]:
    """Run one search. subprocess.run kills and reaps the worker on timeout."""
    if (isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not 0 < timeout_seconds <= 86400):
        return {"error": "invalid_argument", "message": "timeout must be in (0, 86400] seconds"}

    # Resolve the same installation under a source checkout or a virtualenv.
    # Send the query on stdin so it never appears in process listings.
    env = os.environ.copy()
    root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
    try:
        proc = subprocess.run(
            [sys.executable, "-P", "-m", "ai_r._search_timeout"],
            input=json.dumps(kwargs).encode("ascii"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout_seconds, check=True, env=env,
        )
        result = json.loads(proc.stdout)
        if isinstance(result, dict):
            return result
    except subprocess.TimeoutExpired:
        return {"error": "timeout", "message": f"search exceeded {timeout_seconds:g} seconds"}
    except (OSError, subprocess.CalledProcessError, ValueError):
        pass
    return {"error": "search_failed", "message": "search worker failed"}


if __name__ == "__main__":
    from ai_r.mcp_server import search_sessions

    request = json.load(sys.stdin.buffer)
    request.pop("timeout_seconds", None)
    json.dump(search_sessions(**request), sys.stdout)
