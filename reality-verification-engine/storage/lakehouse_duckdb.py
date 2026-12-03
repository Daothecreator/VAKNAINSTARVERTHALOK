#!/usr/bin/env python3
"""Zero-Cluster Embedded DuckDB Analytical Lakehouse & Parquet Snapshot Engine.

Executes:
- Columnar ingestion of normalized multi-layer cylinder observations & entity edges
- Exact `UBIGINT` (`h3_res9_u64`) integer co-location joins across distinct physical/registry layers
- SQL `WITH RECURSIVE` bounded 4–10 hop graph traversal
- Bitemporal `AS OF` transaction-time queries
- Native Apache Parquet (`cylinder_observations.parquet`) export for every Evidence Archive
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb


class DuckDbForensicLakehouse:
    """Embedded DuckDB columnar engine for spatiotemporal joins, recursive CTEs & Parquet snapshots."""

    def __init__(self, db_path: Path | None = None):
        self.db_path_str = str(db_path) if db_path is not None else ":memory:"
        self.conn = duckdb.connect(self.db_path_str)
        self._init_tables()

    def _init_tables(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cylinder_observations (
                query_id          VARCHAR,
                record_id         VARCHAR,
                source_layer      VARCHAR,
                timestamp_utc_ns  BIGINT,
                tx_time_utc_ns    BIGINT,
                lat               DOUBLE,
                lon               DOUBLE,
                elevation_m       DOUBLE,
                h3_res9_u64       UBIGINT,
                h3_res9_hex       VARCHAR,
                h3_res5_u64       UBIGINT,
                attributes_json   VARCHAR
            );
            CREATE TABLE IF NOT EXISTS entity_edges (
                query_id          VARCHAR,
                source_node       VARCHAR,
                target_node       VARCHAR,
                relation          VARCHAR,
                provenance        VARCHAR,
                weight            DOUBLE
            );
            """
        )

    def ingest_query_projection(
        self,
        query_id: str,
        tx_time_utc_ns: int,
        normalized_records: list[dict[str, Any]],
        edges: list[dict[str, Any]],
    ) -> dict[str, Any]:
        obs_rows: list[tuple[Any, ...]] = []
        for rec in normalized_records:
            obs_rows.append(
                (
                    query_id,
                    str(rec.get("record_id", "")),
                    str(rec.get("source_layer", "UNKNOWN")),
                    int(rec.get("timestamp_utc_ns") or tx_time_utc_ns),
                    int(tx_time_utc_ns),
                    float(rec["lat"]) if rec.get("lat") is not None else None,
                    float(rec["lon"]) if rec.get("lon") is not None else None,
                    float(rec.get("elevation_m") or 0.0),
                    int(rec["h3_res9_u64"]) if rec.get("h3_res9_u64") is not None else None,
                    rec.get("h3_res9_hex"),
                    int(rec["h3_res5_u64"]) if rec.get("h3_res5_u64") is not None else None,
                    json.dumps(rec, sort_keys=True, ensure_ascii=False),
                )
            )

        if obs_rows:
            self.conn.executemany(
                "INSERT INTO cylinder_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                obs_rows,
            )

        edge_rows = [
            (
                query_id,
                str(e["source"]),
                str(e["target"]),
                str(e["relation"]),
                str(e.get("provenance", "")),
                float(e.get("weight", 1.0)),
            )
            for e in edges
        ]
        if edge_rows:
            self.conn.executemany(
                "INSERT INTO entity_edges VALUES (?, ?, ?, ?, ?, ?)",
                edge_rows,
            )

        return {"ingested_observations": len(obs_rows), "ingested_edges": len(edge_rows)}

    def sql_h3_colocation_summary(self, query_id: str) -> list[dict[str, Any]]:
        """Run integer UBIGINT H3 co-location aggregation in DuckDB."""
        rows = self.conn.execute(
            """
            SELECT
                h3_res9_u64,
                h3_res9_hex,
                COUNT(*) AS obs_count,
                COUNT(DISTINCT source_layer) AS distinct_layers,
                LIST(DISTINCT source_layer) AS layers
            FROM cylinder_observations
            WHERE query_id = ? AND h3_res9_u64 IS NOT NULL
            GROUP BY h3_res9_u64, h3_res9_hex
            ORDER BY distinct_layers DESC, obs_count DESC
            LIMIT 20
            """,
            [query_id],
        ).fetchall()
        return [
            {
                "h3_res9_u64": int(r[0]),
                "h3_res9_hex": r[1],
                "obs_count": int(r[2]),
                "distinct_layers": int(r[3]),
                "layers": list(r[4]),
            }
            for r in rows
        ]

    def sql_recursive_hops(self, query_id: str, start_node: str, max_hops: int = 6) -> list[dict[str, Any]]:
        """Execute bounded recursive CTE multi-hop path query directly in DuckDB SQL."""
        rows = self.conn.execute(
            """
            WITH RECURSIVE walk(cur_node, hop_depth, path_nodes, path_rels) AS (
                SELECT
                    ?::VARCHAR AS cur_node,
                    0 AS hop_depth,
                    [?::VARCHAR] AS path_nodes,
                    []::VARCHAR[] AS path_rels
                UNION ALL
                SELECT
                    e.target_node,
                    w.hop_depth + 1,
                    list_append(w.path_nodes, e.target_node),
                    list_append(w.path_rels, e.relation)
                FROM walk w
                JOIN entity_edges e
                  ON e.query_id = ? AND e.source_node = w.cur_node
                WHERE w.hop_depth < ?
                  AND NOT list_contains(w.path_nodes, e.target_node)
            )
            SELECT hop_depth, cur_node, path_nodes, path_rels
            FROM walk
            WHERE hop_depth >= 1
            ORDER BY hop_depth DESC
            LIMIT 25
            """,
            [start_node, start_node, query_id, max_hops],
        ).fetchall()
        return [
            {
                "hop_depth": int(r[0]),
                "terminal_node": r[1],
                "path_nodes": list(r[2]),
                "path_rels": list(r[3]),
            }
            for r in rows
        ]

    def bitemporal_as_of_count(self, query_id: str, as_of_tx_utc_ns: int) -> int:
        row = self.conn.execute(
            """
            SELECT COUNT(*) FROM cylinder_observations
            WHERE query_id = ? AND tx_time_utc_ns <= ?
            """,
            [query_id, int(as_of_tx_utc_ns)],
        ).fetchone()
        return int(row[0]) if row else 0

    def export_parquet_snapshot(self, query_id: str, output_parquet_path: Path) -> dict[str, Any]:
        output_parquet_path.parent.mkdir(parents=True, exist_ok=True)
        escaped = str(output_parquet_path).replace("'", "''")
        q_escaped = query_id.replace("'", "''")
        self.conn.execute(
            f"COPY (SELECT * FROM cylinder_observations WHERE query_id = '{q_escaped}' ORDER BY timestamp_utc_ns ASC, record_id ASC) "
            f"TO '{escaped}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        return {
            "parquet_path": str(output_parquet_path),
            "size_bytes": output_parquet_path.stat().st_size if output_parquet_path.exists() else 0,
        }

    def close(self) -> None:
        self.conn.close()
