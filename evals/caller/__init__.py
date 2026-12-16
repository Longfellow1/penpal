"""E9 caller-requirement eval (调用方需求评测).

Each requirement that a caller agent asked for is written as an auto-scored check against a
synthetic fixture library, run through the same MCP server layer a Host uses. A requirement
counts as done only when every one of its checks passes, its scope checks included.

    python -m evals.caller                       # print the ledger, write caller-report.json
    python -m evals.caller --gate                # exit 1 if a requirement listed in ledger.json fails

The ledger lists the requirements that already pass. A feature PR adds its id there; from then on a
regression fails CI. Nothing outside a temp dir is read or written.
"""
