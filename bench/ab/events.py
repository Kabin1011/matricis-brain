"""Print recent daemon event counts by kind (metadata only). Read-only. Standard library only."""
import os
import sqlite3
import sys

db = os.path.join(os.environ["USERPROFILE"], ".matricis", "app", "matricis.db")
since = sys.argv[1] if len(sys.argv) > 1 else "2026-12-04T15:00"
conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
cols = [r[1] for r in conn.execute("PRAGMA table_info(event)")]
time_col = "at" if "at" in cols else cols[1]
for kind, n in conn.execute(
    f"SELECT kind, COUNT(*) FROM event WHERE {time_col} >= ? GROUP BY kind ORDER BY kind", (since,)
):
    print(kind, n)
for row in conn.execute(
    f"SELECT {time_col}, session_id, detail FROM event WHERE kind = 'ROUTE_INJECT' AND {time_col} >= ? ORDER BY {time_col}",
    (since,),
):
    print(*row)
