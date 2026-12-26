#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Launch installed DUGRES clients with their bundled Python and source tree."""

import os
from pathlib import Path
import sys


FLIGHT_SETTINGS = {
    "DUGRES_FLIGHT_HOST": "--host",
    "DUGRES_FLIGHT_PORT": "--port",
    "DUGRES_FLIGHT_TLS_CERT": "--tls-cert",
    "DUGRES_FLIGHT_TLS_KEY": "--tls-key",
    "DUGRES_FLIGHT_SESSION_TTL": "--session-ttl",
    "DUGRES_FLIGHT_MAX_SESSIONS": "--max-sessions",
    "DUGRES_FLIGHT_BATCH_ROWS": "--batch-rows",
    "DUGRES_FLIGHT_MAX_ROWS": "--max-rows",
    "DUGRES_FLIGHT_MAX_BYTES": "--max-bytes",
    "DUGRES_FLIGHT_STATEMENT_TIMEOUT_MS": "--statement-timeout-ms",
    "DUGRES_FLIGHT_TICKET_TTL": "--ticket-ttl",
}


def client_command(program, arguments, environment, prefix):
    """Build an exec call without importing optional packages or logging env."""
    name = Path(program).name
    modules = {"dugres-flight": "src.flight.gateway", "dugres-load": "src.load.loader"}
    if name not in modules:
        raise ValueError("invoke this wrapper as dugres-flight or dugres-load")
    arguments = list(arguments)
    options = []
    if name == "dugres-flight":
        for variable, flag in FLIGHT_SETTINGS.items():
            value = environment.get(variable)
            explicit = any(argument == flag or argument.startswith(flag + "=") for argument in arguments)
            if value and not explicit:
                options.extend([flag, value])
    child_environment = dict(environment)
    for variable in ("PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE"):
        child_environment.pop(variable, None)
    child_environment.update(PYTHONPATH=str(prefix / "share/python"),
                             PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    command = [str(prefix / "python/bin/python"), "-P", "-m", modules[name]] + options + arguments
    return command, child_environment


def main():
    # Derive the installed prefix from the wrapper, so an exported artifact can
    # be relocated as a whole. The Docker image installs it at /opt/dugres.
    prefix = Path(__file__).resolve().parents[1]
    try:
        command, environment = client_command(sys.argv[0], sys.argv[1:], os.environ, prefix)
        os.execve(command[0], command, environment)
    except (OSError, ValueError):
        print("dugres: the packaged client runtime could not start", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
