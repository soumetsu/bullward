"""Compare live market-data feeds side by side (read-only; never places orders).

    python -m scripts.compare_feeds --symbols AAPL,SPY --seconds 60 --options

Writes the markdown report to stdout. Nothing is written into the repository unless --out is given.
--env-file loads only WEBULL_* and SCHWAB_* names from another env file into this process (useful from a
child worktree whose own .env is absent); values are never printed.
"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

from backend import feed_compare


ENV_PREFIXES = ("WEBULL_", "SCHWAB_")


def load_env_file(path: Path) -> int:
    """Copy WEBULL_*/SCHWAB_* settings into os.environ (existing variables win). Returns the count loaded."""
    loaded = 0
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, separator, value = line.strip().removeprefix("export ").partition("=")
        name = name.strip()
        if not separator or not name.startswith(ENV_PREFIXES) or name in os.environ:
            continue
        value = value.strip()
        if value[:1] in ("'", '"') and value[0] in value[1:]:
            value = value[1:value.index(value[0], 1)]
        else:
            value = value.partition(" #")[0].strip()
        os.environ[name] = value
        loaded += 1
    return loaded


async def _run(args):
    from backend import schwab, webull
    try:
        return await feed_compare.compare_feeds(args.symbols, args.seconds, options=args.options)
    finally:
        await webull.aclose_http_client()
        await schwab.get_client().aclose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--symbols", default="AAPL,SPY", help="comma-separated, at most 10")
    parser.add_argument("--seconds", type=float, default=60.0, help="sampling window (1..3600)")
    parser.add_argument("--options", action="store_true", help="also compare near-the-money option chains")
    parser.add_argument("--json", action="store_true", help="print the structured result instead of markdown")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    parser.add_argument("--env-file", type=Path, help="load WEBULL_*/SCHWAB_* settings from this file")
    args = parser.parse_args(argv)
    try:
        args.symbols = feed_compare.parse_symbols(args.symbols)
    except ValueError as error:
        parser.error(str(error))
    if args.env_file:
        try:
            load_env_file(args.env_file)
        except OSError:
            parser.error("Cannot read --env-file.")
    result = asyncio.run(_run(args))
    text = json.dumps(result, indent=2) + "\n" if args.json else feed_compare.render_markdown(result)
    sys.stdout.write(text)
    if args.out:
        args.out.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
