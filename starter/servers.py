"""The servers cache: what this shop's customers own, as far as it knows."""

import json
from contextlib import closing

import zb
from starter.db import db, now


def my_servers(user) -> list[dict]:
    with closing(db()) as c:
        rows = c.execute("SELECT row FROM servers WHERE zb_customer_id = ? ORDER BY id DESC", (user["zb_customer_id"],)).fetchall()
    return [json.loads(r["row"]) for r in rows]


def store_server(row: dict):
    with closing(db()) as c:
        c.execute("INSERT INTO servers VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET row = excluded.row, "
                  "zb_customer_id = excluded.zb_customer_id, updated_at = excluded.updated_at",
                  (row["id"], row["userId"], json.dumps(row), now()))
        c.commit()


def refresh_server(server_id: int):
    """One server from the API into the cache; a deleted one is dropped."""
    try:
        row = zb.get(f"/servers/{server_id}")
    except zb.ZBError as e:
        if e.status == 404:
            row = None
        else:
            raise
    if row is None or row.get("status") == "deleted":
        with closing(db()) as c:
            c.execute("DELETE FROM servers WHERE id = ?", (server_id,))
            c.commit()
        return
    store_server(row)
