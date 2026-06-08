"""
Package entry points for the Mochow MCP server.

Importing this package exposes the CLI-compatible main function and the server
module used by the console script entry point.
"""
from . import server

def main():
    """Run the Mochow MCP server command-line entry point."""
    server.main()

# Optionally expose other important items at package level
__all__ = ['main', 'server']
