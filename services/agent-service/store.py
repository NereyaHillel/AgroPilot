"""The agent database: which farm owns a conversation, and the saved plan adjustments.

The LangGraph checkpointer keeps its own tables in the same database and pool.
"""

from uuid import UUID, uuid4

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS conversations (
    id uuid PRIMARY KEY,
    farm_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
)
""",
    """
CREATE TABLE IF NOT EXISTS plan_adjustments (
    plot_id uuid PRIMARY KEY,
    farm_id uuid NOT NULL,
    percent double precision NOT NULL CHECK (percent BETWEEN -30 AND 30),
    updated_at timestamptz NOT NULL DEFAULT now()
)
""",
)


def open_pool(database_url: str) -> ConnectionPool:
    # autocommit and dict_row are what PostgresSaver requires of its connections.
    return ConnectionPool(
        database_url,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=True,
        check=ConnectionPool.check_connection,  # a restarted database never hands out a dead connection
    )


def create_tables(pool: ConnectionPool) -> None:
    with pool.connection() as conn:
        for statement in SCHEMA:  # one statement per execute: psycopg prepares each one
            conn.execute(statement)


def create_conversation(pool: ConnectionPool, farm_id: UUID) -> UUID:
    conversation_id = uuid4()
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO conversations (id, farm_id) VALUES (%s, %s)", (conversation_id, farm_id)
        )
    return conversation_id


def conversation_farm(pool: ConnectionPool, conversation_id: UUID) -> UUID | None:
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT farm_id FROM conversations WHERE id = %s", (conversation_id,)
        ).fetchone()
    return row["farm_id"] if row else None


def get_adjustment(pool: ConnectionPool, plot_id: str) -> float:
    """The saved percent for a plot, 0 when there is none."""
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT percent FROM plan_adjustments WHERE plot_id = %s", (plot_id,)
        ).fetchone()
    return row["percent"] if row else 0.0


def set_adjustment(pool: ConnectionPool, plot_id: str, farm_id: str, percent: float) -> None:
    """Save the percent for a plot. 0 removes the adjustment."""
    with pool.connection() as conn:
        if percent == 0:
            conn.execute("DELETE FROM plan_adjustments WHERE plot_id = %s", (plot_id,))
            return
        conn.execute(
            """
            INSERT INTO plan_adjustments (plot_id, farm_id, percent) VALUES (%s, %s, %s)
            ON CONFLICT (plot_id) DO UPDATE
            SET farm_id = EXCLUDED.farm_id, percent = EXCLUDED.percent, updated_at = now()
            """,
            (plot_id, farm_id, percent),
        )
