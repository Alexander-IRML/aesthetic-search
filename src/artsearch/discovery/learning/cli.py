from __future__ import annotations

import argparse
import json
from pathlib import Path

from artsearch.discovery.config import load_discovery_config
from artsearch.discovery.learning.service import AcquisitionLearner


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local acquisition learning; never starts collection."
    )
    parser.add_argument("--config", type=Path, default=Path("configs/discovery.default.toml"))
    parser.add_argument("--root", type=Path, default=Path("data/control/learning"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("train")
    promote = commands.add_parser("promote")
    promote.add_argument("--model", required=True)
    commands.add_parser("rollback")
    args = parser.parse_args(argv)
    try:
        service = AcquisitionLearner(args.root, load_discovery_config(args.config).learning)
        if args.command == "train":
            result = service.train()
        elif args.command == "promote":
            service.promote(args.model)
            result = {"promoted": args.model, "mode": service.config.mode}
        elif args.command == "rollback":
            service.store.promote(None, "Operator rollback to deterministic baseline")
            result = {"promoted": None, "execution": "baseline"}
        else:
            result = service.summary()
        print(json.dumps(result, indent=2))
        return 0
    except (ValueError, OSError, KeyError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
