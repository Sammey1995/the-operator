"""The Operator — the operator package: the part that operates/drives.

Imported as `the_operator` (see the shim in the repo root's
the_operator.py): the folder name `operator` belongs to Python's stdlib
module and can never resolve here.
"""

# Marker the root the_operator.py shim checks to tell the real package
# apart from its own half-loaded shim module in sys.modules.
_IS_THE_OPERATOR_PACKAGE = True
