import os
import tempfile
import unittest

from app.agent.nodes.plan_validator import PlanValidator
from app.db.duckdb_client import DuckDBClient
from app.schemas.schema_context import SchemaContext, ColumnContext


class TestPlanValidator(unittest.TestCase):
    """Kiểm thử PlanValidator (AST guard): read-only, Cross-Join, Fan-Trap, cột tồn tại."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmpdir.name, "validator.duckdb")
        client = DuckDBClient(db_path=cls.db_path, read_only=False)
        client.execute_query("CREATE TABLE orders (id BIGINT, customer_id BIGINT, total_amount DOUBLE, status VARCHAR, created_at TIMESTAMP)")
        client.execute_query("CREATE TABLE order_items (order_id BIGINT, product_id BIGINT, quantity INT)")
        client.execute_query("CREATE TABLE customers (id BIGINT, name VARCHAR)")
        cls.client = DuckDBClient(db_path=cls.db_path)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def setUp(self):
        self.validator = PlanValidator(warehouse_client=self.client)
        self.schema_context = SchemaContext(
            selected_tables=["orders", "order_items"],
            table_name="orders",
            join_paths=["INNER JOIN order_items ON orders.id = order_items.order_id"],
            cardinality_warnings=["Quan hệ 1-N giữa 'orders' và 'order_items' có nguy cơ nhân bản dòng (Fan Trap)."],
            relevant_columns=[
                ColumnContext(name="id", table_name="orders", data_type="BIGINT"),
                ColumnContext(name="total_amount", table_name="orders", data_type="DOUBLE"),
                ColumnContext(name="quantity", table_name="order_items", data_type="INT"),
            ],
            prompt_context=""
        )

    def assertBlocked(self, sql, fragment=None):
        res = self.validator.validate(sql)
        self.assertFalse(res.is_valid, f"SQL phải bị chặn: {sql}")
        self.assertEqual(res.risk_level, "BLOCKED")
        if fragment:
            self.assertIn(fragment, " ".join(res.errors))
        return res

    # ── Tầng 1: read-only ──────────────────────────────────────────────
    def test_valid_safe_sql(self):
        res = self.validator.validate("SELECT id, total_amount FROM orders WHERE total_amount > 1000000 LIMIT 10", self.schema_context)
        self.assertTrue(res.is_valid, res.errors)
        self.assertEqual(res.risk_level, "SAFE")

    def test_cte_and_aliases_are_valid(self):
        sql = (
            "WITH monthly AS (SELECT date_trunc('month', created_at) AS m, SUM(total_amount) AS revenue "
            "FROM orders GROUP BY 1) SELECT m, revenue FROM monthly ORDER BY revenue DESC"
        )
        res = self.validator.validate(sql)
        self.assertTrue(res.is_valid, res.errors)

    def test_keyword_inside_string_literal_not_blocked(self):
        res = self.validator.validate("SELECT id FROM orders WHERE status = 'DROP TABLE'")
        self.assertTrue(res.is_valid, res.errors)

    def test_block_destructive_sql(self):
        for sql in [
            "DROP TABLE orders",
            "DELETE FROM orders WHERE id = 1",
            "TRUNCATE TABLE customers",
            "UPDATE orders SET total_amount = 0",
            "INSERT INTO orders VALUES (1, 1, 1, 'x', now())",
            "CREATE TABLE x AS SELECT 1",
        ]:
            self.assertBlocked(sql)

    def test_block_duckdb_side_effects(self):
        for sql in [
            "COPY (SELECT * FROM customers) TO 'leak.csv'",
            "ATTACH 'other.duckdb'",
            "PRAGMA show_tables",
            "SET threads = 1",
            "INSTALL httpfs",
            "SELECT * INTO backup FROM orders",
        ]:
            self.assertBlocked(sql)

    def test_block_file_access_functions(self):
        self.assertBlocked("SELECT * FROM read_csv('/etc/passwd')", "read_csv")
        self.assertBlocked("SELECT * FROM 'secrets.csv'")
        self.assertBlocked("SELECT * FROM glob('*')", "glob")
        self.assertBlocked("SELECT pg_read_file('/etc/passwd')", "pg_read_file")

    def test_block_multiple_statements(self):
        self.assertBlocked("SELECT 1; DROP TABLE orders", "một câu lệnh")

    # ── Tầng 2: Cartesian ─────────────────────────────────────────────
    def test_detect_cartesian_cross_join(self):
        self.assertBlocked("SELECT * FROM orders CROSS JOIN customers", "Cartesian Product")
        self.assertBlocked("SELECT * FROM orders, customers")

    def test_comma_join_with_where_condition_allowed(self):
        res = self.validator.validate("SELECT o.id, c.name FROM orders o, customers c WHERE o.customer_id = c.id")
        self.assertTrue(res.is_valid, res.errors)

    def test_cross_join_single_row_cte_allowed(self):
        sql = (
            "WITH t AS (SELECT SUM(total_amount) AS total FROM orders) "
            "SELECT o.id, o.total_amount / t.total AS share FROM orders o CROSS JOIN t"
        )
        res = self.validator.validate(sql)
        self.assertTrue(res.is_valid, res.errors)

    # ── Tầng 3: Fan-trap ──────────────────────────────────────────────
    def test_detect_fan_trap_warning(self):
        sql = "SELECT SUM(orders.total_amount) FROM orders INNER JOIN order_items ON orders.id = order_items.order_id"
        res = self.validator.validate(sql, self.schema_context)
        self.assertTrue(res.is_valid, res.errors)
        self.assertEqual(res.risk_level, "WARNING")
        self.assertTrue(any("Fan-Trap" in w for w in res.warnings))

    # ── Tầng 4: cột tồn tại ───────────────────────────────────────────
    def test_unknown_column_blocked_with_suggestion(self):
        res = self.assertBlocked("SELECT total_amout FROM orders", "total_amout")
        self.assertIn("total_amount", " ".join(res.errors))

    def test_unknown_qualified_column_blocked(self):
        self.assertBlocked("SELECT o.price FROM orders o", "price")

    # ── Tầng 5: EXPLAIN ───────────────────────────────────────────────
    def test_explain_reports_missing_table(self):
        res = self.validator.validate("SELECT * FROM not_a_table", use_explain=True)
        self.assertFalse(res.is_valid)


if __name__ == "__main__":
    unittest.main()
