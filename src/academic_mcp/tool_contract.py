"""Export and check the MCP schema used to refresh client/plugin definitions.

The checked-in contract includes optional tools; runtime discovery still hides
unconfigured providers. No credentials or deployment configuration are exported.
"""

import argparse
import hashlib
import json
from pathlib import Path


def contract():
    from .server import TOOLS
    return {"tools": [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in TOOLS]}


def serialized():
    return json.dumps(contract(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def digest():
    return hashlib.sha256(serialized().encode()).hexdigest()


def differences(client, server=None):
    """Describe missing/changed tools in a client's exported discovery response."""
    expected = {t["name"]: t for t in (server or contract())["tools"]}
    actual = {t["name"]: t for t in client["tools"]}
    return {"missing": sorted(expected.keys() - actual.keys()),
            "extra": sorted(actual.keys() - expected.keys()),
            "changed": sorted(name for name in expected.keys() & actual.keys()
                              if any(expected[name].get(k) != actual[name].get(k)
                                     for k in ("inputSchema", "outputSchema", "description", "annotations")))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("deploy/tool-contract.json"))
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--against", type=Path, help="Compare a client's saved tools/list JSON response")
    args = parser.parse_args()
    if args.against:
        diff = differences(json.loads(args.against.read_text()))
        print(json.dumps(diff, indent=2))
        raise SystemExit(int(any(diff.values())))
    if args.check:
        if not args.output.exists() or args.output.read_text() != serialized():
            parser.exit(1, "Tool contract changed. Regenerate it with python -m academic_mcp.tool_contract and refresh client discovery.\n")
    else:
        args.output.write_text(serialized(), encoding="utf-8")


if __name__ == "__main__":
    main()
