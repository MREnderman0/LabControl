"""Importable read-only hardware acceptance entry."""

import argparse

from .acceptance import run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource", required=True)
    parser.add_argument("--asset", required=True)
    args = parser.parse_args()
    print(run(args.resource, args.asset, tiny=False))


if __name__ == "__main__":
    main()
