from decimal import Decimal

import pytest

from odoo_inventory_sync import cli
from odoo_inventory_sync.sync import ProductRow, load_rows, sync_products


class FakeClient:
    """In-memory stand-in for OdooClient."""

    def __init__(self, products=None, fail_on_sku=None, *, quants=None):
        self.products = products or []
        self.fail_on_sku = fail_on_sku
        self.quants = quants or []
        self.stock_reads = []
        self.created = []
        self.written = []
        self.calls = []
        self._next_id = 100

    def authenticate(self):
        pass

    def search_read(self, model, domain, fields, limit=None):
        if model == "stock.quant":
            self.stock_reads.append(domain)
            assert all(operator == "=" for _, operator, _ in domain)
            return [
                {field: quant[field] for field in fields}
                for quant in self.quants
                if all(quant.get(field, False) == value for field, _, value in domain)
            ][:limit]
        assert model == "product.product"
        sku = domain[0][2]
        if sku == self.fail_on_sku:
            raise RuntimeError("boom")
        return [p for p in self.products if p["default_code"] == sku][:limit]

    def create(self, model, values):
        self._next_id += 1
        self.created.append((model, values))
        return self._next_id

    def write(self, model, ids, values):
        self.written.append((model, ids, values))
        return True

    def call(self, model, method, *args, **kwargs):
        self.calls.append((model, method, args))


def write_csv(tmp_path, text):
    path = tmp_path / "products.csv"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_rows_valid(tmp_path):
    path = write_csv(tmp_path, "sku,name,price,qty\nA1,Shoe,25.5,10\n")
    rows, errors = load_rows(path)
    assert rows == [ProductRow("A1", "Shoe", 25.5, 10.0)]
    assert errors == []


def test_load_rows_reports_bad_lines_and_duplicates(tmp_path):
    path = write_csv(
        tmp_path,
        "sku,name,price,qty\nA1,Shoe,25,1\nA1,Again,25,1\nB2,Boot,abc,1\nC3,Sandal,-5,1\n,NoSku,1,1\n",
    )
    rows, errors = load_rows(path)
    assert [r.sku for r in rows] == ["A1"]
    assert len(errors) == 4
    assert any("repetido" in e for e in errors)


def test_load_rows_reports_short_rows(tmp_path):
    path = write_csv(tmp_path, "sku,name,price,qty\nA1,Shoe,25,1\nB2,Short\n")
    rows, errors = load_rows(path)
    assert [r.sku for r in rows] == ["A1"]
    assert errors == ["línea 3: faltan valores en price, qty"]


@pytest.mark.parametrize(
    "price, qty", [("nan", "1"), ("inf", "1"), ("-inf", "1"), ("25", "nan"), ("25", "inf")]
)
def test_load_rows_rejects_non_finite_numbers(tmp_path, price, qty):
    path = write_csv(tmp_path, f"sku,name,price,qty\nA1,Shoe,{price},{qty}\n")
    rows, errors = load_rows(path)
    assert rows == []
    assert errors == ["línea 2: price y qty deben ser números finitos"]


def test_load_rows_accepts_utf8_bom(tmp_path):
    # Excel on Windows saves "CSV UTF-8" with a byte order mark
    path = tmp_path / "products.csv"
    path.write_text("sku,name,price,qty\nA1,Shoe,25.5,10\n", encoding="utf-8-sig")
    rows, errors = load_rows(path)
    assert rows == [ProductRow("A1", "Shoe", 25.5, 10.0)]
    assert errors == []


def test_load_rows_missing_columns(tmp_path):
    path = write_csv(tmp_path, "sku,name\nA1,Shoe\n")
    with pytest.raises(ValueError, match="faltan columnas"):
        load_rows(path)


def test_creates_new_product():
    client = FakeClient()
    result = sync_products(client, [ProductRow("A1", "Shoe", 25.0, 3)])
    assert result.created == ["A1"]
    assert client.created[0][1]["default_code"] == "A1"


def test_updates_changed_price_only():
    client = FakeClient([{"id": 7, "default_code": "A1", "name": "Shoe", "list_price": 20.0}])
    result = sync_products(client, [ProductRow("A1", "Shoe", 25.0, 3)])
    assert result.updated == ["A1"]
    assert client.written == [("product.product", [7], {"list_price": 25.0})]


def test_unchanged_product_is_not_written():
    client = FakeClient([{"id": 7, "default_code": "A1", "name": "Shoe", "list_price": 25.0}])
    result = sync_products(client, [ProductRow("A1", "Shoe", 25.0, 3)])
    assert result.unchanged == ["A1"]
    assert client.written == [] and client.created == []


def test_dry_run_never_writes():
    client = FakeClient([{"id": 7, "default_code": "A1", "name": "Old", "list_price": 1.0}])
    rows = [ProductRow("A1", "New", 5.0, 1), ProductRow("B2", "Boot", 9.0, 1)]
    result = sync_products(client, rows, dry_run=True, stock_location_id=8)
    assert result.updated == ["A1"] and result.created == ["B2"]
    assert client.written == [] and client.created == [] and client.calls == []


def test_one_failing_row_does_not_stop_the_run():
    client = FakeClient(fail_on_sku="BAD")
    rows = [ProductRow("BAD", "X", 1.0, 1), ProductRow("OK", "Y", 2.0, 1)]
    result = sync_products(client, rows)
    assert result.created == ["OK"]
    assert len(result.errors) == 1 and "BAD" in result.errors[0]


def test_stock_adjustment_applied_when_location_given():
    client = FakeClient()
    sync_products(client, [ProductRow("A1", "Shoe", 25.0, 12)], stock_location_id=8)
    quant_values = client.created[1][1]
    assert quant_values["inventory_quantity"] == 12 and quant_values["location_id"] == 8
    assert client.calls[0][1] == "action_apply_inventory"


@pytest.fixture
def stock_client():
    return FakeClient(
        [
            {"id": 7, "default_code": "A1", "name": "Zapato", "list_price": 25.0},
            {"id": 9, "default_code": "B2", "name": "Bota", "list_price": 18.0},
        ],
        quants=[
            {"product_id": 7, "location_id": 8, "quantity": 6},
            {"product_id": 7, "location_id": 8, "lot_id": 12, "quantity": 40},
            {"product_id": 7, "location_id": 8, "package_id": 13, "quantity": 50},
            {"product_id": 7, "location_id": 8, "owner_id": 14, "quantity": 60},
            {"product_id": 7, "location_id": 18, "quantity": 10},
            {"product_id": 9, "location_id": 8, "quantity": 4},
            {"product_id": 9, "location_id": 18, "quantity": 4},
        ],
    )


def test_dry_run_records_only_changed_quantities(stock_client):
    rows = [ProductRow("A1", "Zapato", 25, 10), ProductRow("B2", "Bota", 18, 4)]
    preview = sync_products(stock_client, rows, dry_run=True, stock_location_id=8)
    assert preview.unchanged == ["A1", "B2"]
    assert preview.errors == []
    assert [(c.sku, c.location_id, c.old_qty, c.new_qty) for c in preview.stock_changes] == [
        ("A1", 8, 6, 10),
    ]
    elsewhere = sync_products(stock_client, rows, dry_run=True, stock_location_id=18)
    assert elsewhere.stock_changes == [] and elsewhere.errors == []
    assert stock_client.written == stock_client.created == stock_client.calls == []
    assert len(stock_client.stock_reads) == 4


def test_dry_run_new_products_preview_incoming_nonzero_stock(stock_client):
    rows = [ProductRow("C3", "Sandalia", 10, 5.5), ProductRow("D4", "Zueco", 20, 0)]
    result = sync_products(stock_client, rows, dry_run=True, stock_location_id=8)
    assert result.created == ["C3", "D4"]
    assert [(c.sku, c.location_id, c.old_qty, c.new_qty) for c in result.stock_changes] == [
        ("C3", 8, 0, 5.5),
    ]
    assert stock_client.written == stock_client.created == stock_client.calls == []
    assert stock_client.stock_reads == []


def test_dry_run_decrease_to_zero_is_a_change(stock_client):
    rows = [ProductRow("A1", "Zapato", 25, 0)]
    result = sync_products(stock_client, rows, dry_run=True, stock_location_id=8)
    assert [(c.old_qty, c.new_qty) for c in result.stock_changes] == [(6, 0)]
    assert stock_client.written == stock_client.created == stock_client.calls == []


def test_cli_dry_run_reports_stock_preview(tmp_path, monkeypatch, capsys, stock_client):
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli, "OdooClient", lambda *args, **kwargs: stock_client)
    for key in cli.ENV_KEYS:
        monkeypatch.setenv(key, "https://fixture.example.invalid" if key == "ODOO_URL" else "fixture")
    path = write_csv(tmp_path, "sku,name,price,qty\nA1,Zapato,25,10\nB2,Bota,18,4\n")
    argv = [str(path), "--dry-run"]
    assert cli.main(argv + ["--stock-location-id", "8"]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert "cambios de stock=1" in output.out
    assert "A1: stock en ubicación 8: 6.0 -> 10.0" in output.out
    assert "B2:" not in output.out

    assert cli.main(argv + ["--stock-location-id", "18"]) == 0
    output = capsys.readouterr()
    assert "cambios de stock=0" in output.out
    assert "A1:" not in output.out

    stock_client.stock_reads.clear()
    assert cli.main(argv) == 0
    assert "cambios de stock" not in capsys.readouterr().out
    assert stock_client.stock_reads == []
    assert stock_client.written == stock_client.created == stock_client.calls == []


@pytest.mark.parametrize("target", ["0.3", "0.3000000001"])
def test_dry_run_compares_fractional_quants_at_source_precision(tmp_path, stock_client, target):
    stock_client.quants = [
        {"product_id": 7, "location_id": 8, "quantity": 0.1},
        {"product_id": 7, "location_id": 8, "quantity": 0.2},
    ]
    path = write_csv(tmp_path, f"sku,name,price,qty\nA1,Zapato,25,{target}\n")
    rows, errors = load_rows(path)
    assert errors == []
    preview = sync_products(stock_client, rows, dry_run=True, stock_location_id=8)
    assert preview.errors == []
    expected = [] if target == "0.3" else [(Decimal("0.3"), Decimal(target))]
    assert [(c.old_qty, c.new_qty) for c in preview.stock_changes] == expected
    assert stock_client.written == stock_client.created == stock_client.calls == []
