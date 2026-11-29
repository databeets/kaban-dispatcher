"""Entry point of the `kaban-dispatcher` program."""

import sys

from kaban_dispatcher.cli import run


def main() -> None:
    sys.exit(run(sys.argv[1:]))


if __name__ == "__main__":
    main()
