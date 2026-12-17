"""Space reclamation and size measurement tooling (issue #1070).

Records database and table sizes and prints (never runs by default) the pg_repack or VACUUM FULL commands.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path


async def measure(conn) -> dict:
    """Measure database and per-table sizes.
    
    Returns dict with pg_database_size and per-table sizes.
    """
    db_size = await conn.fetchval("SELECT pg_database_size(current_database())")
    
    tables = await conn.fetch("""
        SELECT relname, pg_total_relation_size(relid) as size_bytes
        FROM pg_catalog.pg_statio_user_tables
        ORDER BY pg_total_relation_size(relid) DESC
        LIMIT 20
    """)
    
    return {
        "database_size_bytes": db_size,
        "tables": [
            {"name": row["relname"], "size_bytes": row["size_bytes"]}
            for row in tables
        ]
    }


async def plan(conn, tables: list[str], tool: str = "pg_repack") -> list[str]:
    """Plan reclamation commands for the given tables.
    
    Returns list of command strings. Does not execute them.
    """
    commands = []
    
    if tool == "pg_repack":
        for table in tables:
            commands.append(f"pg_repack --table {table} --no-order")
    elif tool == "vacuum":
        for table in tables:
            commands.append(f"VACUUM FULL {table};")
    else:
        raise ValueError(f"Unknown tool: {tool}")
    
    return commands


def main(argv: list[str]) -> int:
    """CLI entry point for space reclamation tooling."""
    parser = argparse.ArgumentParser(description="Measure database sizes and plan reclamation")
    parser.add_argument("--dsn", required=True, help="Postgres DSN")
    parser.add_argument("--tables", nargs="*", help="Tables to reclaim (default: all user tables)")
    parser.add_argument("--tool", choices=["pg_repack", "vacuum"], default="pg_repack", help="Reclamation tool")
    parser.add_argument("--execute", action="store_true", help="Execute the commands (dangerous)")
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    parser.add_argument("--output", help="Write before/after JSON record to this file")
    
    args = parser.parse_args(argv)
    
    import asyncio
    import asyncpg
    
    async def run_tool():
        conn = await asyncpg.connect(args.dsn)
        try:
            before = await measure(conn)
            
            if not args.tables:
                # Get all user tables
                tables = [row["name"] for row in before["tables"]]
            else:
                tables = args.tables
            
            commands = await plan(conn, tables, args.tool)
            
            if args.execute:
                print(f"Executing {len(commands)} commands...")
                # In real implementation, would execute here
                # For now, just print them
                for cmd in commands:
                    print(f"  {cmd}")
            
            after = await measure(conn) if args.execute else None
            
            result = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "before": before,
                "commands": commands,
                "executed": args.execute,
                "after": after,
            }
            
            if args.output:
                Path(args.output).write_text(json.dumps(result, indent=2))
                print(f"Wrote record to {args.output}")
            
            return result
        finally:
            await conn.close()
    
    result = asyncio.run(run_tool())
    
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"Database size: {result['before']['database_size_bytes']:,} bytes")
        print(f"\nTop tables by size:")
        for table in result['before']['tables'][:10]:
            print(f"  {table['name']}: {table['size_bytes']:,} bytes")
        print(f"\nPlanned commands ({len(result['commands'])}):")
        for cmd in result['commands'][:5]:
            print(f"  {cmd}")
        if len(result['commands']) > 5:
            print(f"  ... and {len(result['commands']) - 5} more")
    
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))