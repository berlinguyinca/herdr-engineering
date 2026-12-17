"""Check index plans for duplicate actor-event indexes (issue #1069).

Identifies redundant indexes on fabric_events that duplicate the unique (actor, event_id) index.
"""
from __future__ import annotations

import argparse
import json
import sys


async def redundant_indexes(conn) -> list[str]:
    """Identify redundant indexes on fabric_events that duplicate the unique index.
    
    Returns a list of index names that can be safely dropped.
    """
    # Get all indexes on fabric_events
    indexes = await conn.fetch("""
        SELECT indexname, indexdef
        FROM pg_indexes
        WHERE tablename = 'fabric_events'
        AND indexname LIKE '%actor%event%'
    """)
    
    redundant = []
    
    for row in indexes:
        indexdef = row["indexdef"].lower()
        indexname = row["indexname"]
        
        # Skip the unique constraint index
        if "unique" in indexdef:
            continue
        
        # Check if this index duplicates the unique (actor_id, event_id) index
        # Look for indexes on (actor_id, event_id) or (actor, event_id)
        if ("actor_id" in indexdef and "event_id" in indexdef) or \
           ("actor" in indexdef and "event_id" in indexdef):
            redundant.append(indexname)
    
    return redundant


def main(argv: list[str]) -> int:
    """CLI entry point for index plan check."""
    parser = argparse.ArgumentParser(description="Check for redundant actor-event indexes")
    parser.add_argument("--dsn", required=True, help="Postgres DSN")
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    
    args = parser.parse_args(argv)
    
    import asyncio
    import asyncpg
    
    async def run_check():
        conn = await asyncpg.connect(args.dsn)
        try:
            return await redundant_indexes(conn)
        finally:
            await conn.close()
    
    redundant = asyncio.run(run_check())
    
    if args.json:
        print(json.dumps(redundant, indent=2))
    else:
        if not redundant:
            print("No redundant actor-event indexes found.")
        else:
            print("Redundant indexes that can be dropped:")
            for name in redundant:
                print(f"  {name}")
    
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))