"""Explicit read-only formal-session entry for a selected PM100D2."""

import argparse

from .acceptance import run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource", required=True)
    parser.add_argument("--serial", required=True)
    args = parser.parse_args()
    print(run(args.resource, args.serial))


if __name__ == "__main__":
    main()
