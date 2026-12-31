"""Console entry points. They check for a login node before loading bathos, which is the slow part."""

from __future__ import annotations

import sys

from bathos.remote_exec import is_login_node_name, refuse_on_login_node


def main() -> None:
    argv = sys.argv[1:]
    refuse_on_login_node(argv)
    if argv == ["--version"]:
        import socket

        if is_login_node_name(socket.gethostname()):
            from bathos import __version__

            print(__version__)
            return
    from bathos.cli_cyclopts import app

    app()


def mcp_main() -> None:
    refuse_on_login_node(["mcp"])
    from bathos.mcp import mcp_server

    mcp_server()
