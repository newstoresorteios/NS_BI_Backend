from decimal import Decimal

import pytest

import app.adaptor as adaptor_module
from app.adaptor import Adaptor, _order_detail, _sale_status, order_payment_fee


@pytest.fixture(autouse=True)
def tray_settings(monkeypatch):
    monkeypatch.setattr(
        adaptor_module,
        "settings",
        lambda: type(
            "Config",
            (),
            {
                "tray_adaptor_url": "https://tray.example",
                "tray_adaptor_token": "internal-token",
            },
        )(),
    )


@pytest.mark.asyncio
async def test_list_translates_tray_products_and_pagination(monkeypatch):
    async def fake_get(self, path, *, params=None, retries=8, store=None):
        assert path == "/internal/products"
        assert params == {"page": 1, "limit": 50}
        return {
            "success": True,
            "paging": {"total": 75, "page": 1, "limit": 50},
            "products": [
                {
                    "id": 10,
                    "name": "Relógio",
                    "reference": "NS-10",
                    "current_price": 299.9,
                    "stock": 7,
                    "available": True,
                    "modified": "2026-09-17T12:00:00-03:00",
                }
            ],
        }

    monkeypatch.setattr(Adaptor, "_get", fake_get)
    client = Adaptor()
    result = await client.list("products")

    assert result["data"][0]["codigo"] == "NS-10"
    assert result["data"][0]["preco_tabela"] == 299.9
    assert result["nextCursor"].startswith("tray-page:2:")
    assert result["checkpointCursor"].startswith("tray-page:2:")
    assert client._headers() == {"Authorization": "Bearer internal-token"}


@pytest.mark.asyncio
async def test_orders_use_small_pages_for_frequent_checkpoints(monkeypatch):
    async def fake_get(self, path, *, params=None, retries=8, store=None):
        assert path == "/internal/orders"
        assert params == {"page": 1, "limit": 10, "sort": "id_desc"}
        return {
            "paging": {"total": 0, "page": 1, "limit": 10},
            "orders": [],
        }

    monkeypatch.setattr(Adaptor, "_get", fake_get)

    result = await Adaptor().list("orders")

    assert result["data"] == []
    assert result["nextCursor"] is None


@pytest.mark.asyncio
async def test_orders_migrate_ascending_cursor_to_newest_first(monkeypatch):
    async def fake_get(self, path, *, params=None, retries=8, store=None):
        assert path == "/internal/orders"
        assert params == {"page": 1, "limit": 10, "sort": "id_desc"}
        return {
            "paging": {"total": 20, "page": 1, "limit": 10},
            "orders": [{"id": 99, "date": "2026-09-18"}],
        }

    monkeypatch.setattr(Adaptor, "_get", fake_get)

    result = await Adaptor().list("orders", "tray-page:12:|2026-09-11")

    assert result["data"][0]["id"] == 99
    assert result["nextCursor"].startswith("tray-order-desc-page:2:")


@pytest.mark.asyncio
async def test_order_history_uses_explicit_date_range_and_resumable_page(monkeypatch):
    async def fake_get(self, path, *, params=None, retries=8, store=None):
        assert path == "/internal/orders"
        assert params == {
            "page": 3,
            "limit": 50,
            "sort": "id_asc",
            "date": "2025-01-01,2026-09-30 23:59:59",
        }
        return {
            "paging": {"total": 200, "page": 3, "limit": 50},
            "orders": [
                {"id": 900, "date": "2025-01-10"},
                {"id": 901, "date": "2025-02-10"},
            ],
        }

    monkeypatch.setattr(Adaptor, "_get", fake_get)

    result = await Adaptor().list(
        "orders-history",
        "tray-order-date-history-page:3:2025-01-01|2026-09-30|2025-02-28",
    )

    assert [row["id"] for row in result["data"]] == [900, 901]
    assert result["nextCursor"].startswith(
        "tray-order-date-history-page:4:2025-01-01|2026-09-30|"
    )


@pytest.mark.asyncio
async def test_history_rejects_ignored_date_filter(monkeypatch):
    async def fake_get(self, path, *, params=None, retries=8, store=None):
        return {"orders": [{"id": 9, "date": "2026-09-30"}],
                "paging": {"total": 1, "page": 1, "limit": 50}}
    monkeypatch.setattr(Adaptor, "_get", fake_get)
    with pytest.raises(ValueError, match="fora do período"):
        await Adaptor().list("orders-history", "tray-order-date-history-page:1:2025-01-01|2025-12-31|")


@pytest.mark.asyncio
async def test_order_detail_complements_header_when_complete_only_has_items(monkeypatch):
    calls = []

    async def fake_get(self, path, *, params=None, retries=8, store=None):
        calls.append(path)
        if path.endswith("/complete"):
            return {
                "order": {"id": 17128, "status": "FINALIZADO"},
                "products": [
                    {"product_id": 10, "name": "Produto", "quantity": 1, "price": 20}
                ]
            }
        return {
            "order": {
                "id": 17128,
                "date": "2025-04-10",
                "customer_id": 99,
                "status": "FINALIZADO",
                "total": "20.00",
            }
        }

    monkeypatch.setattr(Adaptor, "_get", fake_get)

    result = await Adaptor().detail("orders", "17128")

    assert calls == [
        "/internal/orders/17128/complete",
        "/internal/orders/17128",
    ]
    assert result["data_emissao"] == "2025-04-10"
    assert result["cliente_id"] == 99
    assert result["itens"][0]["produto_id"] == 10


@pytest.mark.asyncio
async def test_customer_preserves_complete_registration(monkeypatch):
    async def fake_get(self, path, *, params=None, retries=8, store=None):
        assert path == "/internal/customers"
        assert params == {"page": 1, "limit": 50, "sort": "id_desc"}
        return {
            "paging": {"total": 1, "page": 1, "limit": 50},
            "customers": [
                {
                    "id": "customer-1",
                    "name": "Pessoa Cliente",
                    "email": "lead@example.com",
                    "phone": "1133334444",
                    "cellphone": "11999999999",
                    "rg": "1234567",
                    "birth_date": "1990-01-01",
                    "observation": "Lead prioritario",
                    "credit_limit": "2500.00",
                    "addresses": [{"id": "address-1", "city": "Sao Paulo"}],
                }
            ],
        }

    monkeypatch.setattr(Adaptor, "_get", fake_get)

    customer = (await Adaptor().list("customers"))["data"][0]

    assert customer["emails"][0]["email"] == "lead@example.com"
    assert customer["telefone"] == "1133334444"
    assert customer["celular"] == "11999999999"
    assert customer["rg"] == "1234567"
    assert customer["observacao"] == "Lead prioritario"
    assert customer["enderecos"][0]["id"] == "address-1"
    assert customer["tray"]["credit_limit"] == "2500.00"


@pytest.mark.asyncio
async def test_customers_migrate_ascending_cursor_to_newest_first(monkeypatch):
    async def fake_get(self, path, *, params=None, retries=8, store=None):
        assert path == "/internal/customers"
        assert params == {"page": 1, "limit": 50, "sort": "id_desc"}
        return {
            "paging": {"total": 100, "page": 1, "limit": 50},
            "customers": [{"id": "newest", "name": "Cliente recente"}],
        }

    monkeypatch.setattr(Adaptor, "_get", fake_get)

    result = await Adaptor().list("customers", "tray-page:40:|2025-09-29")

    assert result["data"][0]["id"] == "newest"
    assert result["nextCursor"].startswith("tray-customer-desc-page:2:")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resource", "path", "key"),
    [
        ("product-properties", "/internal/products/properties", "properties"),
        ("variants", "/internal/products/variants", "variants"),
        ("brands", "/internal/brands", "brands"),
        ("kits", "/internal/kits", "kits"),
        ("customer-addresses", "/internal/customer-addresses", "addresses"),
        ("coupons", "/internal/coupons", "coupons"),
        (
            "distribution-centers",
            "/internal/inventory/distribution-centers",
            "distribution_centers",
        ),
    ],
)
async def test_extended_resources_preserve_normalized_payload(
    monkeypatch,
    resource,
    path,
    key,
):
    async def fake_get(self, requested_path, *, params=None, retries=8, store=None):
        assert requested_path == path
        assert params == {"page": 1, "limit": 50}
        return {
            "paging": {"total": 1, "page": 1, "limit": 50},
            key: [{"id": "source-1", "name": "Preservado", "extra": {"x": 1}}],
        }

    monkeypatch.setattr(Adaptor, "_get", fake_get)

    result = await Adaptor().list(resource)

    assert result["data"] == [
        {"id": "source-1", "name": "Preservado", "extra": {"x": 1}}
    ]


def test_order_complete_preserves_every_item_and_discount():
    result = _order_detail(
        {
            "order": {
                "id": 123,
                "status": "FINALIZADO",
                "status_group": "completed",
                "total": "180.00",
                "shipment": "SEDEX",
                "shipment_value": "24.90",
                "sending_code": "BR123",
                "sending_date": "2026-09-10T12:00:00Z",
                "tracking_url": "https://tracking.example/BR123",
                "dc_id": "4",
            },
            "customer_address": {"city": "São Paulo", "state": "SP"},
            "products": [
                {
                    "product_id": 7,
                    "name": "Produto A",
                    "quantity": 2,
                    "price": "90.00",
                    "original_price": "100.00",
                },
                {
                    "product_id": 8,
                    "name": "Produto B",
                    "quantity": 1,
                    "price": "30.00",
                    "original_price": "30.00",
                },
            ],
        },
        "123",
    )

    assert result["status"] == "order"
    assert len(result["itens"]) == 2
    assert Decimal(result["itens"][0]["desconto"]) == Decimal("20.00")
    assert result["itens"][1]["produto_id"] == 8
    assert result["metodo_envio"] == "SEDEX"
    assert result["valor_frete"] == "24.90"
    assert result["status_envio"] == "delivered"
    assert result["codigo_rastreio"] == "BR123"
    assert result["centro_distribuicao_id"] == "4"
    assert result["cidade_entrega"] == "São Paulo"
    assert result["tray"]["order"]["id"] == 123


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"status_group": "cancelled"}, "cancelled"),
        ({"status_group": "awaiting_payment", "has_payment": False}, "quote"),
        ({"status_group": "awaiting_shipment"}, "order"),
        ({"status_group": "completed"}, "order"),
    ],
)
def test_tray_status_is_mapped_to_analytics_status(payload, expected):
    assert _sale_status(payload) == expected


def test_payment_fee_survives_list_complete_and_legacy_storage():
    listed = {"id": "20", "payment_method_rate": "12.25"}
    complete = {"order": {"id": "20"}, "payment": {"payment_method_rate": "12.25", "interest": "25.00"}}
    assert order_payment_fee(listed) == "12.25"
    assert _order_detail(complete, "20")["taxa_pagamento"] == "12.25"
    assert order_payment_fee({"tray": complete}) == "12.25"
    assert order_payment_fee({"payment": {"payment_method_rate": "0", "interest": "25"}}) is None
