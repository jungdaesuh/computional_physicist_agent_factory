"""First-party, pure numpy/scipy solver callables wrapped by adapters.

Each module exposes a ``solve(solver_config, seed) -> dict`` callable resolved by
the execution backend (``module:solve`` entrypoint). Solvers are deterministic
given ``(solver_config, seed)``, emit only JSON-serialisable values, and import
nothing from ``factory`` (so they run identically in-process and in the sandbox
child by file-path load). The shared tier->config knobs and helpers live in
``factory.adapter.solvers.support``.
"""
