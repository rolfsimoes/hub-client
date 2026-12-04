"""The `hub` command line."""

import argparse
import sys


def main(argv=None):
    """Entry point of the `hub` command."""
    parser = argparse.ArgumentParser(
        prog="hub",
        description="Command line client for JupyterHub and Jupyter Server.",
    )
    parser.parse_args(argv)
    parser.print_usage(sys.stderr)
    return 2
