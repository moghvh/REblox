"""Commands of this package: setup, doctor."""
from __future__ import annotations


def register(sub) -> None:
    """Add the commands to the main parser. Heavy imports belong inside the handlers."""
    p = sub.add_parser("setup", help="register the MCP server and the skill with installed coding agents")
    p.add_argument("--client", action="append", choices=("claude", "cursor", "codex"),
                   help="agent to set up, repeatable (default: every one found)")
    p.add_argument("--apply", action="store_true", help="write the changes (default: only print them)")
    p.add_argument("--remove", action="store_true", help="take the registration and the skill out again")
    p.add_argument("--catalog", action="store_true", help="print the table of MCP tools and stop")
    p.add_argument("--home", help="home directory to work in instead of yours (for tests)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_setup)
    p = sub.add_parser("doctor", help="what is ready and what is missing, with how to fix it (no memory scan)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_doctor)


def _setup(args) -> int:
    from .setup import cli_setup
    return cli_setup(args)


def _doctor(args) -> int:
    from .doctor import cli_doctor
    return cli_doctor(args)
