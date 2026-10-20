"""romper's subcommands, one module per command.

Each module defines ``register(subparsers)``. It adds one parser to
``subparsers`` and sets ``run`` on it with ``set_defaults``: a function that
takes the parsed arguments and returns the exit code.
"""
