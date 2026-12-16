#!/usr/bin/env python3
"""The Operator — entry point.

Usage:
  python3 panel.py status [--json]
  python3 panel.py ask gemini|chatgpt|perplexity "prompt" [--json]
  python3 panel.py serve            # MCP server on stdio
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))

# Pin the STDLIB `operator` module in sys.modules before this file's
# directory can shadow it. The operator/ package folder sits next to
# this file, and this file's directory lands at sys.path[0] — ahead of
# the stdlib — so any stdlib module that imports `operator` before it
# has been loaded (functools and collections do, the moment anything
# imports them) would be handed our package folder instead and die on
# `from operator import eq`. Whether that happens otherwise depends on
# what the interpreter happened to preload, i.e. on the machine — so pin
# it deterministically: take this directory off the path, import the
# stdlib module (a leaf; it imports nothing that can recurse), put the
# directory back. Once `operator` is in sys.modules, later imports of it
# resolve there and never consult the path again.
sys.path = [p for p in sys.path
            if os.path.abspath(os.path.join(os.getcwd(), p)) != _HERE]
import operator as _stdlib_operator  # noqa: F401
sys.path.insert(0, _HERE)

# The operator package lives next to this file, not on the caller's path:
# panel.py gets invoked from arbitrary working directories (scheduled
# jobs, other machines' shells, MCP host configs), so anchor the import
# to this file's own location rather than the cwd — otherwise the same
# command would work in one shell and fail with ModuleNotFoundError in
# another. The package is imported as `the_operator` via the shim in
# the_operator.py: the folder is named `operator/`, but that name belongs
# to Python's stdlib module and can never resolve to this folder.
import the_operator  # noqa: F401  (registers the operator/ package under this name)
from the_operator.panel import main

if __name__ == "__main__":
    sys.exit(main())
