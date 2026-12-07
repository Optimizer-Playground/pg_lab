"""Regression tests for the cleanup of Set() hints when a hinted query does not finish normally.

pg_lab restores GUCs that were changed by Set() hints in its ExecutorEnd hook. If a hinted query fails or is cancelled
after planning, ExecutorEnd never runs and the cleanup list is released together with the transaction memory. Older
versions kept pointing to that memory, so the next statement that ran from the plan cache (and hence skipped the
planner) used the dangling list. Depending on the state of the freed memory, this crashed the backend, raised
"pfree called with invalid pointer", or silently overwrote GUCs that the user had set in the meantime.

These tests only need a running server with pg_lab loaded, no specific database.
"""

from __future__ import annotations

import os
import unittest

import psycopg
import psycopg.errors

PROBE_QUERY = "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"

FAILING_HINTED_QUERY = """
    /*=pg_lab= Set(enable_nestloop = 'off') Set(enable_hashjoin = 'off') */
    SELECT 1 / (c.relpages - c.relpages) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
"""

SLOW_HINTED_QUERY = """
    /*=pg_lab= Set(enable_nestloop = 'off') Set(enable_hashjoin = 'off') */
    SELECT pg_sleep(5), count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
"""

# Repeat each scenario a couple of times: with intact (freed but not reused) memory the old bug does not always crash.
N_ROUNDS = 10


class GucCleanupAfterError(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = psycopg.connect(
            dbname=os.environ.get("PGDATABASE", "postgres"),
            host=os.environ.get("PGHOST", "localhost"),
            autocommit=True,
        )
        self.cur = self.conn.cursor()
        self.cur.execute("DEALLOCATE ALL")
        self.cur.execute(f"PREPARE probe AS {PROBE_QUERY}")  # type: ignore
        self.cur.execute("EXECUTE probe")

    def tearDown(self) -> None:
        try:
            self.conn.close()
        except psycopg.DatabaseError:
            pass

    def show(self, guc: str) -> str:
        # SHOW is a utility statement and does not run the planner, so it does not reset the cleanup state on its own
        self.cur.execute(f"SHOW {guc}")  # type: ignore
        row = self.cur.fetchone()
        assert row is not None
        return row[0]

    def assertSessionGucsSurvive(self) -> None:
        """Changes GUCs without planning, runs a cached plan and checks that nothing reverted the changes."""
        self.cur.execute("SET enable_nestloop = off")
        self.cur.execute("SET enable_hashjoin = off")

        self.cur.execute("EXECUTE probe")  # would run ExecutorEnd on the stale cleanup list
        self.cur.fetchall()

        self.assertEqual(self.show("enable_nestloop"), "off")
        self.assertEqual(self.show("enable_hashjoin"), "off")

        self.cur.execute("RESET enable_nestloop")
        self.cur.execute("RESET enable_hashjoin")

    def test_error_after_planning(self) -> None:
        for _ in range(N_ROUNDS):
            with self.assertRaises(psycopg.errors.DivisionByZero):
                self.cur.execute(FAILING_HINTED_QUERY)  # type: ignore

            self.assertEqual(self.show("enable_nestloop"), "on")
            self.assertSessionGucsSurvive()

    def test_statement_timeout(self) -> None:
        for _ in range(N_ROUNDS):
            self.cur.execute("SET statement_timeout TO 50")
            with self.assertRaises(psycopg.errors.QueryCanceled):
                self.cur.execute(SLOW_HINTED_QUERY)  # type: ignore
            self.cur.execute("SET statement_timeout TO 0")

            self.assertEqual(self.show("enable_nestloop"), "on")
            self.assertSessionGucsSurvive()

    def test_client_side_prepared_statement(self) -> None:
        # Mirrors the original report: psycopg prepares the statement on the server instead of an explicit PREPARE
        for _ in range(N_ROUNDS):
            with self.assertRaises(psycopg.errors.DivisionByZero):
                self.cur.execute(FAILING_HINTED_QUERY)  # type: ignore

            self.cur.execute("SET enable_nestloop = off")
            self.cur.execute(PROBE_QUERY, prepare=True)  # type: ignore
            self.cur.fetchall()
            self.assertEqual(self.show("enable_nestloop"), "off")
            self.cur.execute("RESET enable_nestloop")

    def test_error_in_subtransaction(self) -> None:
        # The cleanup list lives in the subtransaction's memory, which is freed when we roll back to the savepoint
        for _ in range(N_ROUNDS):
            with self.conn.transaction():
                with self.assertRaises(psycopg.errors.DivisionByZero):
                    with self.conn.transaction():  # savepoint
                        self.cur.execute(FAILING_HINTED_QUERY)  # type: ignore

                self.assertEqual(self.show("enable_nestloop"), "on")
                self.assertSessionGucsSurvive()

    def test_error_in_plpgsql_exception_block(self) -> None:
        for _ in range(N_ROUNDS):
            self.cur.execute("""
                DO $$ BEGIN
                    PERFORM 1 / (c.relpages - c.relpages)
                    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                    /*=pg_lab= Set(enable_nestloop = 'off') */;
                EXCEPTION WHEN division_by_zero THEN NULL;
                END $$
            """)
            self.assertSessionGucsSurvive()

    def test_successful_query_restores_hinted_gucs(self) -> None:
        self.cur.execute("/*=pg_lab= Set(enable_mergejoin = 'off') */ SELECT count(*) FROM pg_class")
        self.cur.fetchall()
        self.assertEqual(self.show("enable_mergejoin"), "on")


if __name__ == "__main__":
    unittest.main()
