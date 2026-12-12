"""Import shim for The Operator's operator package.

The part of The Operator that drives lives in the `operator/` folder, but
it cannot be imported under the name `operator`: that is Python's own
stdlib module, already present in sys.modules in every interpreter, so
`import operator` can never reach this folder. This shim registers the
folder's package under the name `the_operator` instead. Entry points
(panel.py, the Gemini web worker, the tests) do:

    import the_operator            # runs this shim, registers the package
    from the_operator.panel import ...

and every module inside the package imports its siblings as
`the_operator.<module>`. The stdlib `operator` module is never touched.
Entry points pin the stdlib module in sys.modules BEFORE putting the
repo root on sys.path (see panel.py): the operator/ folder would
otherwise shadow it for any stdlib module not yet loaded.
"""

import importlib.util
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))

# While this shim itself is loading, sys.modules["the_operator"] is the
# shim module — so "already registered" must mean the real package (it
# carries a __path__ into operator/ and the marker its __init__ sets),
# not merely "the name is present".
_existing = sys.modules.get("the_operator")
if getattr(_existing, "_IS_THE_OPERATOR_PACKAGE", False) is not True:
    _spec = importlib.util.spec_from_file_location(
        "the_operator",
        os.path.join(_HERE, "operator", "__init__.py"),
        submodule_search_locations=[os.path.join(_HERE, "operator")],
    )
    _package = importlib.util.module_from_spec(_spec)
    sys.modules["the_operator"] = _package
    _spec.loader.exec_module(_package)
