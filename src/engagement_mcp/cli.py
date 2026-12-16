"""Command line: serve, seed-demo, hash-token, check."""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys

from engagement_mcp.access import AccessPolicy, hash_token
from engagement_mcp.config import Settings


def _serve(args: argparse.Namespace) -> None:
    from engagement_mcp.server import build_server

    settings = Settings.from_env()
    if args.transport == "stdio":
        server = build_server(settings, transport="stdio")
        server.run("stdio")
    else:
        base = f"http://{args.host}:{args.port}"
        server = build_server(settings, transport="http", http_base_url=base)
        server.run("streamable-http", host=args.host, port=args.port, stateless_http=True, json_response=True)


def _seed(args: argparse.Namespace) -> None:
    from engagement_mcp import seed

    if args.database_url:
        n = seed.seed_postgres(args.database_url)
        print(f"seeded {n} sync runs into Postgres")
    else:
        n = seed.seed_sqlite(args.path)
        print(f"seeded {n} sync runs into {args.path}")


def _hash_token(args: argparse.Namespace) -> None:
    token = args.token or secrets.token_urlsafe(32)
    if not args.token:
        print(f"token (give this to the user, store it nowhere else): {token}")
    print(f"token_sha256 (put this in access.yaml): {hash_token(token)}")


def _check(args: argparse.Namespace) -> None:
    """Print which backend each source uses and what a given user can see. Makes no network calls."""
    from engagement_mcp.access import TOOL_SOURCES
    from engagement_mcp.config import SOURCES

    settings = Settings.from_env()
    policy = AccessPolicy.from_yaml(settings.access_config)
    principal = policy.for_user(args.user or settings.user)
    out = {
        "backends": {s: settings.backend(s) for s in SOURCES},
        "user": principal.name,
        "role": principal.role,
        "sources": sorted(principal.sources),
        "customers": sorted(principal.customers),
        "visible_tools": [t for t in TOOL_SOURCES if principal.can_see_tool(t)],
        "access_config": str(settings.access_config),
        "customers_config": str(settings.customers_config),
    }
    print(json.dumps(out, indent=2))


def _call(args: argparse.Namespace) -> None:
    """Call one job directly (no MCP client needed) and print the JSON result."""
    from engagement_mcp.service import EngagementService

    settings = Settings.from_env()
    policy = AccessPolicy.from_yaml(settings.access_config)
    principal = policy.for_user(args.user or settings.user)
    params = json.loads(args.params or "{}")

    async def run() -> dict:
        svc = EngagementService.build(settings)
        try:
            if not principal.can_see_tool(args.tool):
                return {"error": f"tool {args.tool} is not available to role {principal.role}"}
            method = getattr(svc, args.tool)
            return await method(principal, **params)
        finally:
            await svc.aclose()

    print(json.dumps(asyncio.run(run()), indent=2))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="engagement-mcp")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the MCP server")
    p.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.set_defaults(func=_serve)

    p = sub.add_parser("seed-demo", help="create the sync-run database with synthetic history")
    p.add_argument("--path", default="demo.db", help="SQLite file to (re)create")
    p.add_argument("--database-url", help="seed Postgres instead (needs a role that can create tables)")
    p.set_defaults(func=_seed)

    p = sub.add_parser("hash-token", help="generate a bearer token for HTTP and its hash for access.yaml")
    p.add_argument("--token", help="hash this token instead of generating one")
    p.set_defaults(func=_hash_token)

    p = sub.add_parser("check", help="show configured backends and what a user can see")
    p.add_argument("--user")
    p.set_defaults(func=_check)

    p = sub.add_parser(
        "call",
        help='run one tool without an MCP client, e.g. call engagement_status \'{"customer": "northwind-freight"}\'',
    )
    p.add_argument("tool")
    p.add_argument("params", nargs="?")
    p.add_argument("--user")
    p.set_defaults(func=_call)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":  # pragma: no cover
    main(sys.argv[1:])
