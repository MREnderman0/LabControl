"""Explicit read-only formal-session entry for one KDC101."""

import argparse

from .acceptance import run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    args = parser.parse_args()
    print(run(args.serial))


if __name__ == "__main__":
    main()
