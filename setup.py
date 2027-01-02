"""Use fresh staging for wheel builds, including rebuilds from a working tree."""

import sys
from tempfile import TemporaryDirectory

from setuptools import setup

if "bdist_wheel" in sys.argv[1:]:
    # Incremental build/lib can contain deleted modules and newer, stale copies.
    with TemporaryDirectory(prefix="ai-r-wheel-") as build_base:
        setup(options={"build": {"build_base": build_base}})
else:
    setup()
