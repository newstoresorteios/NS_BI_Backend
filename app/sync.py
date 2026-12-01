import asyncio
import logging
from contextlib import suppress
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text

from app.adaptor import adaptor, order_history_cursor, order_payment_fee
from app.config import settings
from app.database import SessionLocal
from app.domain.order_status import VALID_SALE_STATUSES, status_sql_in
from app.models import (
    Carrier,
    Category,
    CommercialPolicy,
    Customer,
    CustomerSegment,
    Order,
    OrderItem,
    OrderType,
    PaymentCondition,
    PriceTable,
    Product,
    ProductPrice,
    Seller,
    SyncRun,
    SyncState,
    TrayEntity,
)

log = logging.getLogger("uvicorn.error")
BR_TZ = ZoneInfo("America/Sao_Paulo")
_STORE_REF_SKIP = {"loja_id", "tray_id"}


_extra_stores_ctx: ContextVar[tuple[str, ...] | None] = ContextVar(
    "tray_extra_stores", default=None
)


def extra_store_codes() -> list[str]:
    current = _extra_stores_ctx.get()
    if current is not None:
        return list(current)
    return list(settings().extra_store_codes)


def stores_from_adaptor_health(payload: dict) -> list[str]:
    """Extra Tray stores published by the adaptor. The default store stays bare."""
    default = str(payload.get("store_id") or "").strip()
    found: list[str] = []
    listed = payload.get("configured_stores")
    if not isinstance(listed, list):
        return found
    for item in listed:
        code = str(item).strip()
        if code.isdigit() and code != default and code not in found:
            found.append(code)
    return found


def _fetch_configured_extra_stores() -> list[str]:
    base = (settings().tray_adaptor_url or "").strip().rstrip("/")
    if not base:
        return []
    try:
        response = httpx.get(f"{base}/health/tray", timeout=20)
        response.raise_for_status()
        payload = response.json()
    except Exception:
        log.warning("Não foi possível ler as lojas configuradas no TRAYadaptor")
        return []
    if not isinstance(payload, dict):
        return []
    return stores_from_adaptor_health(payload)


def _resolve_extra_stores() -> list[str]:
    codes = list(settings().extra_store_codes)
    for code in _fetch_configured_extra_stores():
        if code not in codes:
            codes.append(code)
    return codes


def _prefix_ref(store: str, value):
    if value is None or value == "":
        return value
    text = str(value)
    prefix = f"{store}:"
    if text.startswith(prefix):
        return text
    return f"{prefix}{text}"


def _is_store_ref(key: str) -> bool:
    return key == "id" or (key.endswith("_id") and key not in _STORE_REF_SKIP)


def namespace_store_row(row: dict, store: str) -> dict:
    """Keep the second store from colliding with the primary store's ids."""
    original = row.get("id")
    original_text = "" if original is None else str(original)
    cloned = dict(row)
    for key, value in list(cloned.items()):
        if _is_store_ref(key):
            cloned[key] = _prefix_ref(store, value)
    for list_key in ("itens", "items"):
        items = cloned.get(list_key)
        if not isinstance(items, list):
            continue
        cloned[list_key] = [
            _namespace_item(item, store) if isinstance(item, dict) else item
            for item in items
        ]
    cloned["loja_id"] = store
    cloned["tray_id"] = original_text
    if "numero" in cloned:
        cloned["numero"] = original_text
    return cloned


def _namespace_item(item: dict, store: str) -> dict:
    cloned = dict(item)
    for key, value in list(cloned.items()):
        if _is_store_ref(key):
            cloned[key] = _prefix_ref(store, value)
    return cloned


def _store_of_mercos_id(mercos_id: str) -> tuple[str | None, str]:
    store, separator, raw = str(mercos_id).partition(":")
    if separator and raw and store in set(extra_store_codes()):
        return store, raw
    return None, str(mercos_id)

MAX_PAGES = 5000
RESOURCE_PAUSE_SECONDS = 5
RATE_LIMIT_PAUSE_SECONDS = 180
MISSING_DETAIL_BATCH = 5
MISSING_DETAIL_MAX_BATCHES = 20
SYNC_LEASE_TTL = timedelta(minutes=2)
SYNC_HEARTBEAT_SECONDS = 20
SYNC_COORDINATION_LOCK = "ns_bi_sync_tray"
_order_detail_blocked = False
DIMENSION_MODELS = {
    "categories": Category,
    "segments": CustomerSegment,
    "order-types": OrderType,
    "payment-conditions": PaymentCondition,
    "price-tables": PriceTable,
    "carriers": Carrier,
    "commercial-policies": CommercialPolicy,
}
CATALOG_RESOURCES = (
    "categories",
    "brands",
    "product-properties",
    "products",
    "variants",
    "customers",
    "customer-addresses",
    "users",
    "kits",
    "coupons",
    "distribution-centers",
    "shipping-methods",
)
OPTIONAL_CATALOG_RESOURCES = {
    "categories",
    "brands",
    "product-properties",
    "variants",
    "customer-addresses",
    "users",
    "kits",
    "coupons",
    "distribution-centers",
    "shipping-methods",
}
RAW_ENTITY_RESOURCES = OPTIONAL_CATALOG_RESOURCES - {"categories", "users"}
# Keep financial data fresh before starting the slower catalog resources.
SYNC_RESOURCES = ("orders", *CATALOG_RESOURCES)
ORDER_SYNC_RESOURCES = ("customers", "customer-addresses", "orders")
# The new store must not wait for the primary store's full customer walk.
EXTRA_STORE_ORDER_RESOURCES = ("orders", "customers", "customer-addresses")
ORDER_HISTORY_RESOURCE = "orders-history"


class OrderDetailBatchError(Exception):
    def __init__(self, failed: int, first_error: Exception):
        self.failed = failed
        self.first_error = first_error
        super().__init__(f"{failed} detalhe(s) de pedido falharam: {first_error}")


def dt(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BR_TZ)
    return parsed.astimezone(timezone.utc)


def f(value):
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, (int, float)):
        number = Decimal(str(value))
    else:
        text = str(value).strip()
        # BR: 1.234.567,89 → 1234567.89
        if "," in text and "." in text:
            text = text.replace(".", "").replace(",", ".")
        elif "," in text:
            text = text.replace(",", ".")
        try:
            number = Decimal(text)
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(
                f"Valor numérico inválido recebido da fonte: {value!r}"
            ) from exc
    if not number.is_finite():
        raise ValueError(f"Valor numérico não finito recebido da fonte: {value!r}")
    return number


def optional_decimal(row: dict, *keys: str) -> Decimal | None:
    for key in keys:
        if row.get(key) is not None and row.get(key) != "":
            return f(row[key])
    return None


def _customer_emails(row: dict) -> list[dict]:
    values: list[dict] = []
    seen: set[str] = set()
    candidates = row.get("emails") if isinstance(row.get("emails"), list) else []
    tray = row.get("tray") if isinstance(row.get("tray"), dict) else {}
    for candidate in [*candidates, tray.get("email")]:
        value = candidate.get("email") if isinstance(candidate, dict) else candidate
        email = str(value or "").strip()
        key = email.lower()
        if not email or key in seen:
            continue
        seen.add(key)
        values.append({"email": email, "principal": len(values) == 0})
    return values


def _customer_phones(row: dict) -> list[dict]:
    values: list[dict] = []
    seen: set[str] = set()
    tray = row.get("tray") if isinstance(row.get("tray"), dict) else {}
    for kind, value in (
        ("celular", row.get("celular") or tray.get("cellphone")),
        ("telefone", row.get("telefone") or tray.get("phone")),
    ):
        phone = str(value or "").strip()
        key = "".join(character for character in phone if character.isdigit()) or phone
        if not phone or key in seen:
            continue
        seen.add(key)
        values.append({"tipo": kind, "numero": phone, "principal": len(values) == 0})
    return values


def _customer_addresses(row: dict) -> list[dict]:
    addresses = row.get("enderecos") or row.get("addresses")
    if not isinstance(addresses, list):
        addresses = []
    result = [dict(value) for value in addresses if isinstance(value, dict)]
    primary = {
        "address": row.get("endereco"),
        "number": row.get("numero"),
        "complement": row.get("complemento"),
        "neighborhood": row.get("bairro"),
        "city": row.get("cidade"),
        "state": row.get("estado"),
        "zip_code": row.get("cep"),
        "primary": True,
    }
    if any(
        value not in (None, "") for key, value in primary.items() if key != "primary"
    ):
        result.insert(0, primary)
    return result


def _merge_customer_address(existing: list | None, address: dict) -> list[dict]:
    values = [dict(value) for value in (existing or []) if isinstance(value, dict)]
    address_id = str(address.get("id") or "")
    if address_id:
        values = [value for value in values if str(value.get("id") or "") != address_id]
    elif address in values:
        return values
    values.append(dict(address))
    return values


def _state_code(value) -> str | None:
    text_value = str(value or "").strip().upper()
    return text_value if len(text_value) == 2 and text_value.isalpha() else None


def _order_line_items(row: dict) -> list | None:
    if "itens" in row:
        items = row.get("itens")
    elif "items" in row:
        items = row.get("items")
    else:
        return None
    return items if isinstance(items, list) else None


async def _hydrate_order_details(
    rows: list[dict], store: str | None = None
) -> list[dict]:
    """Fetch details when the v2 list payload omits the items key.

    Tray order lists omit line items, so the complete-order endpoint is used.
    """
    global _order_detail_blocked
    hydrated: list[dict] = []
    for row in rows:
        items = _order_line_items(row)
        if items is not None or _order_detail_blocked:
            hydrated.append(row)
            continue
        mercos_id = str(row.get("id") or "")
        if not mercos_id:
            raise ValueError("Pedido sem id no payload de listagem")
        try:
            if store:
                detail = await adaptor.detail("orders", mercos_id, store=store)
            else:
                detail = await adaptor.detail("orders", mercos_id)
        except HTTPException as exc:
            if exc.status_code == 404:
                log.warning(
                    "Pedido Tray %s não encontrado durante hidratação; ignorando",
                    mercos_id,
                )
                continue
            if exc.status_code in {401, 403}:
                _order_detail_blocked = True
                log.warning(
                    "Detalhe do pedido %s indisponível (%s); seguindo com a listagem",
                    mercos_id,
                    exc.status_code,
                )
                hydrated.append(row)
                continue
            raise
        detail_id = str(detail.get("id") or mercos_id)
        if detail_id != mercos_id:
            raise ValueError(
                f"Detalhe do pedido {mercos_id} retornou id divergente {detail_id}"
            )
        hydrated.append({**row, **detail, "id": mercos_id})
    return hydrated


def _orders_missing_items(limit: int) -> list[str]:
    with SessionLocal() as db:
        candidates = db.scalars(
            select(Order)
            .where(
                func.coalesce(Order.item_count, 0) == 0,
                status_sql_in(Order.status, VALID_SALE_STATUSES),
            )
            .order_by(Order.issued_at.desc())
            .limit(max(limit * 5, limit))
        ).all()
        missing: list[str] = []
        for order in candidates:
            raw = order.raw if isinstance(order.raw, dict) else {}
            if "itens" in raw or "items" in raw:
                continue
            missing.append(str(order.mercos_id))
            if len(missing) >= limit:
                break
        return missing


def _persist_order_detail_rows(rows: list[dict]) -> int:
    with SessionLocal() as db:
        result = _upsert_rows(db, "orders", rows)
        db.commit()
        return int(result["persisted"])


async def _backfill_missing_order_details() -> int:
    if _order_detail_blocked:
        return 0
    repaired = 0
    for _ in range(MISSING_DETAIL_MAX_BATCHES):
        ids = await asyncio.to_thread(_orders_missing_items, MISSING_DETAIL_BATCH)
        if not ids:
            break
        grouped: dict[str | None, list[str]] = {}
        for mercos_id in ids:
            store, raw_id = _store_of_mercos_id(mercos_id)
            grouped.setdefault(store, []).append(raw_id)
        try:
            rows = []
            for store, raw_ids in grouped.items():
                hydrated = await _hydrate_order_details(
                    [{"id": raw_id} for raw_id in raw_ids],
                    store=store,
                )
                if store:
                    hydrated = [namespace_store_row(row, store) for row in hydrated]
                rows.extend(hydrated)
        except OrderDetailBatchError as exc:
            log.warning("Backfill de itens Tray interrompido: %s", exc)
            break
        if not any(_order_line_items(row) for row in rows):
            log.warning("Backfill de itens Tray sem detalhe disponível; interrompendo")
            break
        persisted = await asyncio.to_thread(_persist_order_detail_rows, rows)
        repaired += persisted
    if repaired:
        log.info("Backfill de itens Tray: %s pedidos atualizados", repaired)
    return repaired


def _upsert_rows(db, resource: str, rows: list):
    persisted = 0
    items_persisted = 0
    for row in rows:
        mid = str(row.get("id"))
        if resource == "customers":
            obj = db.scalar(
                select(Customer).where(Customer.mercos_id == mid)
            ) or Customer(mercos_id=mid)
            obj.name = row.get("nome") or row.get("razao_social") or "Sem nome"
            obj.document = row.get("cnpj") or row.get("cpf")
            obj.city = row.get("cidade")
            obj.state = _state_code(row.get("estado"))
            emails = _customer_emails(row)
            phones = _customer_phones(row)
            obj.emails = emails
            obj.phones = phones
            obj.addresses = _customer_addresses(row)
            obj.email = emails[0]["email"] if emails else None
            obj.phone = phones[0]["numero"] if phones else None
            obj.contact_profile = {
                "birthDate": row.get("data_nascimento"),
                "gender": row.get("genero"),
                "newsletter": row.get("newsletter"),
                "observation": row.get("observacao"),
                "lastPurchase": row.get("ultima_compra"),
                "lastVisit": row.get("ultima_visita"),
                "totalOrders": row.get("total_pedidos"),
            }
            if "segmento_id" in row:
                obj.segment_mercos_id = str(row.get("segmento_id") or "") or None
            if "data_criacao" in row:
                obj.created_at_source = dt(row.get("data_criacao"))
            if "ativo" in row:
                obj.active = bool(row["ativo"])
            obj.source_updated_at = dt(row.get("ultima_alteracao"))
            obj.raw = row
            db.add(obj)
            persisted += 1
        elif resource == "products":
            obj = db.scalar(select(Product).where(Product.mercos_id == mid)) or Product(
                mercos_id=mid
            )
            obj.code = str(row.get("codigo") or "")
            obj.name = row.get("nome") or "Sem nome"
            obj.category_id = str(row.get("categoria_id") or "") or None
            obj.category_mercos_id = obj.category_id
            obj.unit = row.get("unidade")
            obj.list_price = f(row.get("preco_tabela"))
            if "preco_minimo" in row:
                obj.minimum_price = optional_decimal(row, "preco_minimo")
            obj.stock = f(row.get("saldo_estoque"))
            if "ultima_alteracao" in row:
                obj.source_updated_at = dt(row.get("ultima_alteracao"))
            if "data_criacao" in row:
                obj.created_at_source = dt(row.get("data_criacao"))
            obj.active = bool(row.get("ativo", True))
            obj.raw = row
            db.add(obj)
            persisted += 1
        elif resource == "users":
            obj = db.scalar(select(Seller).where(Seller.mercos_id == mid)) or Seller(
                mercos_id=mid
            )
            obj.name = row.get("nome") or row.get("email") or "Sem nome"
            obj.active = bool(row.get("ativo", True))
            obj.raw = row
            db.add(obj)
            persisted += 1
        elif resource in {"orders", ORDER_HISTORY_RESOURCE}:
            obj = db.scalar(select(Order).where(Order.mercos_id == mid)) or Order(
                mercos_id=mid, number=mid, status="unknown"
            )
            if "numero" in row:
                obj.number = str(row.get("numero") or mid)
            if "cliente_id" in row:
                obj.customer_mercos_id = str(row.get("cliente_id") or "") or None
            if any(key in row for key in ("criador_id", "usuario_id", "vendedor_id")):
                obj.seller_mercos_id = (
                    str(
                        row.get("criador_id")
                        or row.get("usuario_id")
                        or row.get("vendedor_id")
                        or ""
                    )
                    or None
                )
            if "status" in row or "situacao" in row:
                obj.status = str(
                    row.get("status")
                    if row.get("status") is not None
                    else row.get("situacao") or "unknown"
                )
            if any(
                key in row
                for key in ("data_emissao", "data_criacao", "ultima_alteracao")
            ):
                issued_at = dt(
                    row.get("data_emissao")
                    or row.get("data_criacao")
                    or row.get("ultima_alteracao")
                )
                if issued_at is not None:
                    obj.issued_at = issued_at
            if "total" in row:
                obj.total = f(row.get("total"))
            if "desconto" in row:
                obj.discount = f(row.get("desconto"))
            items_present = "itens" in row or "items" in row
            source_items = (
                row.get("itens") or row.get("items") or []
                if items_present
                else []
            )
            items = [
                item
                for item in source_items
                if str(item.get("excluido", False)).lower() not in {"true", "1"}
            ]
            derived_discount = Decimal("0")
            complete_item_prices = bool(items)
            for item in items:
                list_unit = optional_decimal(item, "preco_tabela")
                net_unit = optional_decimal(
                    item,
                    "preco_liquido",
                    "preco_unitario",
                    "preco",
                )
                if list_unit is None or net_unit is None:
                    complete_item_prices = False
                    continue
                derived_discount += max(
                    (list_unit - net_unit) * f(item.get("quantidade")),
                    Decimal("0"),
                )
            if "tipo_pedido_id" in row:
                obj.order_type_mercos_id = str(row.get("tipo_pedido_id") or "") or None
            if "condicao_pagamento_id" in row:
                obj.payment_condition_mercos_id = (
                    str(row.get("condicao_pagamento_id") or "") or None
                )
            if "tabela_preco_id" in row:
                obj.price_table_mercos_id = (
                    str(row.get("tabela_preco_id") or "") or None
                )
            if "transportadora_id" in row:
                obj.carrier_mercos_id = str(row.get("transportadora_id") or "") or None
            if "politica_comercial_id" in row:
                obj.commercial_policy_mercos_id = (
                    str(row.get("politica_comercial_id") or "") or None
                )
            explicit_gross = optional_decimal(row, "total_bruto", "valor_bruto")
            financial_present = any(
                key in row
                for key in (
                    "total_bruto",
                    "valor_bruto",
                    "total_liquido",
                    "valor_liquido",
                    "total",
                    "valor_desconto",
                    "desconto_valor",
                    "desconto_percentual",
                    "percentual_desconto",
                )
            )
            if financial_present:
                obj.net_total = optional_decimal(
                    row, "total_liquido", "valor_liquido", "total"
                )
            explicit_discount = optional_decimal(
                row,
                "valor_desconto",
                "desconto_valor",
            )
            if financial_present or items_present:
                obj.discount_value = (
                    explicit_discount
                    if explicit_discount is not None
                    else derived_discount
                    if complete_item_prices
                    else None
                )
                obj.gross_total = (
                    explicit_gross
                    if explicit_gross is not None
                    else (
                        obj.net_total + derived_discount
                        if complete_item_prices and obj.net_total is not None
                        else obj.gross_total
                    )
                )
            explicit_discount_percent = optional_decimal(
                row,
                "desconto_percentual",
                "percentual_desconto",
            )
            if financial_present or items_present:
                obj.discount_percent = explicit_discount_percent
                if (
                    explicit_discount_percent is None
                    and obj.gross_total
                    and obj.discount_value is not None
                ):
                    obj.discount_percent = (
                        obj.discount_value / obj.gross_total * 100
                    )
            if items_present:
                obj.item_count = len(items)
                obj.sku_count = len(
                    {
                        str(item.get("produto_id"))
                        for item in items
                        if item.get("produto_id") is not None
                    }
                )
            logistics_fields = {
                "metodo_envio_id": ("shipping_method_id", lambda value: str(value or "") or None),
                "metodo_envio": ("shipping_method", lambda value: str(value or "").strip() or None),
                "valor_frete": ("shipping_cost", lambda _: optional_decimal(row, "valor_frete")),
                "status_envio": ("shipment_status", lambda value: str(value or "").strip() or None),
                "codigo_rastreio": ("tracking_code", lambda value: str(value or "").strip() or None),
                "url_rastreio": ("tracking_url", lambda value: str(value or "").strip() or None),
                "data_envio": ("shipped_at", dt),
                "data_entrega": ("delivered_at", dt),
                "previsao_entrega": ("estimated_delivery", lambda value: str(value or "").strip() or None),
                "integrador_envio": ("shipment_integrator", lambda value: str(value or "").strip() or None),
                "centro_distribuicao_id": ("distribution_center_id", lambda value: str(value or "") or None),
                "cidade_entrega": ("shipping_city", lambda value: str(value or "").strip() or None),
                "estado_entrega": ("shipping_state", lambda value: str(value or "").strip().upper() or None),
            }
            for source_key, (attribute, converter) in logistics_fields.items():
                if source_key in row:
                    setattr(obj, attribute, converter(row.get(source_key)))
            if "data_criacao" in row:
                obj.source_created_at = dt(row.get("data_criacao"))
            if "ultima_alteracao" in row:
                obj.source_updated_at = dt(row.get("ultima_alteracao"))
            previous_raw = obj.raw if isinstance(obj.raw, dict) else {}
            obj.raw = {**previous_raw, **row}
            if fee := order_payment_fee(row) or order_payment_fee(previous_raw):
                obj.raw["taxa_pagamento"] = fee
            db.add(obj)
            db.flush()
            if items_present:
                db.execute(delete(OrderItem).where(OrderItem.order_mercos_id == mid))
            for pos, item in enumerate(source_items if items_present else []):
                q = f(item.get("quantidade"))
                list_unit = optional_decimal(item, "preco_tabela")
                unit = optional_decimal(
                    item,
                    "preco_liquido",
                    "preco_unitario",
                    "preco",
                    "preco_tabela",
                ) or Decimal("0")
                total = f(item.get("subtotal") or item.get("total") or (q * unit))
                db.add(
                    OrderItem(
                        order_mercos_id=mid,
                        position=pos,
                        mercos_item_id=(
                            str(
                                item.get("id")
                                or item.get("item_id")
                                or item.get("pedido_item_id")
                                or ""
                            )
                            or None
                        ),
                        product_mercos_id=str(item.get("produto_id") or "") or None,
                        code=str(
                            item.get("produto_codigo") or item.get("codigo") or ""
                        ),
                        name=item.get("produto_nome")
                        or item.get("nome")
                        or item.get("descricao")
                        or "Produto",
                        quantity=q,
                        list_unit_price=list_unit,
                        unit_price=unit,
                        discount=f(
                            item.get("desconto") or item.get("desconto_de_cupom")
                        ),
                        total=total,
                        excluded=(
                            str(item.get("excluido", False)).lower() in {"true", "1"}
                        ),
                        raw=item,
                    )
                )
                items_persisted += 1
            persisted += 1
        elif resource in DIMENSION_MODELS:
            model = DIMENSION_MODELS[resource]
            obj = db.scalar(select(model).where(model.mercos_id == mid)) or model(
                mercos_id=mid
            )
            obj.name = row.get("nome") or row.get("descricao") or "Sem nome"
            if "ativo" in row:
                obj.active = bool(row["ativo"])
            obj.source_updated_at = dt(row.get("ultima_alteracao"))
            if resource == "categories":
                obj.parent_mercos_id = (
                    str(row.get("categoria_pai_id") or row.get("pai_id") or "") or None
                )
            obj.raw = row
            db.add(obj)
            persisted += 1
        elif resource == "product-prices":
            product_id = str(row.get("produto_id") or "")
            price_table_id = str(row.get("tabela_preco_id") or "")
            if not product_id or not price_table_id:
                raise ValueError("Preço de produto sem produto_id ou tabela_preco_id")
            obj = db.scalar(
                select(ProductPrice).where(
                    ProductPrice.product_mercos_id == product_id,
                    ProductPrice.price_table_mercos_id == price_table_id,
                )
            ) or ProductPrice(
                product_mercos_id=product_id,
                price_table_mercos_id=price_table_id,
            )
            obj.price = f(row.get("preco"))
            obj.source_updated_at = dt(row.get("ultima_alteracao"))
            obj.raw = row
            db.add(obj)
            persisted += 1
        elif resource in RAW_ENTITY_RESOURCES:
            obj = db.scalar(
                select(TrayEntity).where(
                    TrayEntity.resource == resource,
                    TrayEntity.source_id == mid,
                )
            ) or TrayEntity(resource=resource, source_id=mid)
            obj.payload = row
            obj.source_updated_at = dt(
                row.get("modified") or row.get("updated") or row.get("updated_at")
            )
            obj.synced_at = datetime.now(timezone.utc)
            db.add(obj)
            if resource == "customer-addresses":
                customer_id = str(row.get("customer_id") or "")
                customer = (
                    db.scalar(select(Customer).where(Customer.mercos_id == customer_id))
                    if customer_id
                    else None
                )
                if customer is not None:
                    customer.addresses = _merge_customer_address(
                        customer.addresses, row
                    )
                    customer.city = customer.city or row.get("city")
                    customer.state = customer.state or row.get("state")
                    raw = dict(customer.raw or {})
                    raw["customer_addresses"] = customer.addresses
                    customer.raw = raw
                    db.add(customer)
            persisted += 1
    return {"persisted": persisted, "itemsPersisted": items_persisted}


def _lease_is_active(state, now: datetime) -> bool:
    if state is None or state.status != "running":
        return False
    heartbeat = state.heartbeat_at
    if heartbeat is None:
        return False
    if heartbeat.tzinfo is None:
        heartbeat = heartbeat.replace(tzinfo=timezone.utc)
    return heartbeat >= now - SYNC_LEASE_TTL


def _acquire_sync_coordination_lock(db) -> None:
    """Serialize short sync state transactions across service instances."""
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:resource))"),
            {"resource": SYNC_COORDINATION_LOCK},
        )


def interrupt_running_syncs(reason: str = "Sincronização interrompida") -> int:
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        _acquire_sync_coordination_lock(db)
        states = list(
            db.scalars(
                select(SyncState)
                .where(SyncState.status == "running")
                .order_by(SyncState.resource)
                .with_for_update()
            )
        )
        runs = list(
            db.scalars(
                select(SyncRun)
                .where(SyncRun.status == "running")
                .order_by(SyncRun.id)
                .with_for_update()
            )
        )
        for state in states:
            state.status = "interrupted"
            state.error = reason
            state.lease_token = None
            db.add(state)
        for run in runs:
            run.status = "interrupted"
            run.finished_at = now
            run.error = reason
            db.add(run)
        db.commit()
        return len(states)


def active_sync_resources(
    stale_reason: str = "Lease de sincronização expirou",
) -> list[str]:
    """Return live leases and release orphaned runs atomically."""
    now = datetime.now(timezone.utc)
    active: list[str] = []
    with SessionLocal() as db:
        _acquire_sync_coordination_lock(db)
        states = list(
            db.scalars(
                select(SyncState)
                .where(SyncState.status == "running")
                .order_by(SyncState.resource)
                .with_for_update()
            )
        )
        for state in states:
            if _lease_is_active(state, now):
                active.append(state.resource)
                continue
            state.status = "interrupted"
            state.error = stale_reason
            state.lease_token = None
            db.add(state)
            runs = db.scalars(
                select(SyncRun).where(
                    SyncRun.resource == state.resource,
                    SyncRun.status == "running",
                )
            ).all()
            for run in runs:
                run.status = "interrupted"
                run.finished_at = now
                run.error = stale_reason
                db.add(run)
        db.commit()
    return active


def _refresh_sync_heartbeat(resource: str, lease_token: str) -> bool:
    with SessionLocal() as db:
        state = db.get(SyncState, resource)
        if (
            state is None
            or state.status != "running"
            or state.lease_token != lease_token
        ):
            return False
        state.heartbeat_at = datetime.now(timezone.utc)
        db.add(state)
        db.commit()
        return True


async def _keep_sync_lease_alive(resource: str, lease_token: str) -> None:
    while True:
        await asyncio.sleep(SYNC_HEARTBEAT_SECONDS)
        alive = await asyncio.to_thread(
            _refresh_sync_heartbeat,
            resource,
            lease_token,
        )
        if not alive:
            return


def _claim_sync(resource: str, full: bool, started_at: datetime):
    """Atomically claim a resource across workers and service instances."""
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        _acquire_sync_coordination_lock(db)
        busy = db.scalars(select(SyncState)).all()
        for other in busy:
            if other.resource == resource:
                continue
            if _lease_is_active(other, now):
                return None
        state = db.scalar(
            select(SyncState).where(SyncState.resource == resource).with_for_update()
        )
        if state is None:
            state = SyncState(resource=resource)
            db.add(state)
            db.flush()
        heartbeat = state.heartbeat_at
        if heartbeat is not None and heartbeat.tzinfo is None:
            heartbeat = heartbeat.replace(tzinfo=timezone.utc)
        if (
            state.status == "running"
            and heartbeat is not None
            and heartbeat >= now - SYNC_LEASE_TTL
        ):
            return None

        if state.status == "running":
            stale_runs = db.scalars(
                select(SyncRun).where(
                    SyncRun.resource == resource,
                    SyncRun.status == "running",
                )
            ).all()
            for stale_run in stale_runs:
                stale_run.status = "interrupted"
                stale_run.finished_at = now
                stale_run.error = "Lease de sincronização expirou"
                db.add(stale_run)

        token = str(uuid4())
        cursor_before = state.cursor
        # Older releases saved either the source watermark or the last page
        # read, instead of the next page. Recover the checkpoint from the audit
        # history so 4,300 products resume at page 87 and completed dimensions
        # do not reload their last page.
        if not full and resource not in {"orders", "customers"}:
            legacy_run = db.scalar(
                select(SyncRun)
                .where(
                    SyncRun.resource == resource,
                    SyncRun.mode == "full",
                    SyncRun.status.in_(("success", "interrupted", "partial")),
                    SyncRun.pages > 0,
                )
                .order_by(SyncRun.pages.desc(), SyncRun.id.desc())
                .limit(1)
            )
            current_page = 0
            if cursor_before and cursor_before.startswith("tray-page:"):
                try:
                    current_page = int(cursor_before.split(":", 2)[1])
                except (ValueError, IndexError):
                    current_page = 0
            if legacy_run is not None and current_page <= legacy_run.pages:
                watermark = cursor_before or legacy_run.cursor_after or ""
                if watermark.startswith("tray-page:"):
                    watermark = watermark.split("|", 1)[-1]
                cursor_before = f"tray-page:{legacy_run.pages + 1}:|{watermark}"
                state.cursor = cursor_before
                db.add(state)
        state.status = "running"
        state.error = None
        state.lease_token = token
        state.heartbeat_at = now
        db.add(state)
        run = SyncRun(
            resource=resource,
            mode="full" if full else "incremental",
            status="running",
            started_at=started_at,
            cursor_before=cursor_before,
            cursor_after=cursor_before,
            details={},
        )
        db.add(run)
        db.flush()
        run_id = run.id
        db.commit()
        return run_id, token, cursor_before


def _persist_sync_page(
    run_id: int,
    lease_token: str,
    resource: str,
    rows: list,
    *,
    page_cursor: str | None,
    next_pages: int,
    received: int,
    persisted: int,
    failed: int,
    details_consulted: int,
    items_persisted: int,
    upsert_resource: str | None = None,
):
    with SessionLocal() as db:
        _acquire_sync_coordination_lock(db)
        state = db.scalar(
            select(SyncState).where(SyncState.resource == resource).with_for_update()
        )
        if state is None or state.lease_token != lease_token:
            raise RuntimeError(f"Lease de sincronização perdida para {resource}")
        stats = _upsert_rows(db, upsert_resource or resource, rows)
        next_persisted = persisted + stats["persisted"]
        next_items_persisted = items_persisted + stats["itemsPersisted"]
        state.cursor = page_cursor or state.cursor
        state.records = next_persisted
        state.status = "running"
        state.error = None
        state.heartbeat_at = datetime.now(timezone.utc)
        db.add(state)
        run = db.get(SyncRun, run_id)
        if run is None:
            raise RuntimeError(f"Execução de sync {run_id} não encontrada")
        run.cursor_after = page_cursor
        run.pages = next_pages
        run.received = received
        run.persisted = next_persisted
        run.failed = failed
        run.details = {
            "detailsConsulted": details_consulted,
            "itemsPersisted": next_items_persisted,
        }
        db.add(run)
        db.commit()
        return next_persisted, next_items_persisted


def _finish_sync_run(
    run_id: int,
    lease_token: str,
    resource: str,
    *,
    status: str,
    pages: int,
    received: int,
    persisted: int,
    failed: int,
    cursor_after: str | None,
    details_consulted: int,
    items_persisted: int,
    started_at: datetime,
    error: str | None,
):
    finished_at = datetime.now(timezone.utc)
    with SessionLocal() as db:
        _acquire_sync_coordination_lock(db)
        state = db.get(SyncState, resource) or SyncState(resource=resource)
        owns_lease = state.lease_token == lease_token
        if owns_lease:
            state.status = status
            state.records = persisted
            state.error = error
            state.lease_token = None
            state.heartbeat_at = finished_at
            if status == "success":
                state.last_success_at = finished_at
            db.add(state)
        run = db.get(SyncRun, run_id)
        if run is not None:
            run.status = status
            run.finished_at = finished_at
            run.cursor_after = cursor_after
            run.pages = pages
            run.received = received
            run.persisted = persisted
            run.failed = failed
            run.details = {
                "detailsConsulted": details_consulted,
                "itemsPersisted": items_persisted,
                "durationSeconds": round(
                    (finished_at - started_at).total_seconds(),
                    3,
                ),
            }
            run.error = error
            db.add(run)
        db.commit()
        return {
            "resource": state.resource,
            "cursor": state.cursor,
            "records": state.records,
            "status": status if owns_lease else "interrupted",
            "runId": run_id,
        }


async def sync_resource(
    resource: str,
    full=False,
    *,
    raise_http=True,
    hydrate_details: bool = True,
    store: str | None = None,
):
    # Short DB sessions only — never hold a pooler connection during Tray HTTP waits.
    # A missing cursor already performs the required initial import. Afterwards
    # every execution must resume from the committed checkpoint. Old clients may
    # still send full=true, so enforce incremental mode at this lowest layer.
    if full:
        log.info(
            "Ignoring full sync request for %s; incremental mode is mandatory", resource
        )
    full = False
    tray_resource = resource
    if store:
        if not str(store).isdigit():
            raise HTTPException(422, "Código de loja inválido")
        resource = f"{tray_resource}@{store}"
    started_at = datetime.now(timezone.utc)
    claim = await asyncio.to_thread(_claim_sync, resource, full, started_at)
    if claim is None:
        return {
            "resource": resource,
            "status": "running",
            "message": "Sincronização Tray já está em andamento",
        }
    run_id, lease_token, cursor_before = claim
    cursor = None if full else cursor_before
    heartbeat_task = asyncio.create_task(_keep_sync_lease_alive(resource, lease_token))

    pages = 0
    received = 0
    persisted = 0
    failed = 0
    details_consulted = 0
    items_persisted = 0
    committed_cursor = cursor_before
    try:
        for _ in range(MAX_PAGES):
            if store:
                result = await adaptor.list(tray_resource, cursor, store=store)
            else:
                result = await adaptor.list(tray_resource, cursor)
            rows = result.get("data") or []
            if not rows:
                break
            received += len(rows)
            if hydrate_details and tray_resource in {"orders", ORDER_HISTORY_RESOURCE}:
                details_needed = sum(
                    1 for row in rows if _order_line_items(row) is None
                )
                try:
                    rows = await _hydrate_order_details(rows, store=store)
                    details_consulted += details_needed
                except OrderDetailBatchError as exc:
                    details_consulted += details_needed
                    failed += exc.failed
                    raise
            if store:
                rows = [namespace_store_row(row, store) for row in rows]
            next_cursor = result.get("nextCursor")
            page_cursor = result.get("pageCursor") or next_cursor or cursor
            checkpoint_cursor = (
                next_cursor
                or (
                    page_cursor
                    if tray_resource in {"orders", "customers"}
                    else result.get("checkpointCursor")
                )
                or page_cursor
                or committed_cursor
            )
            next_pages = pages + 1
            next_persisted, next_items_persisted = await asyncio.to_thread(
                _persist_sync_page,
                run_id,
                lease_token,
                resource,
                rows,
                # While more pages exist the checkpoint must be the next page,
                # not merely the last modification timestamp.
                page_cursor=checkpoint_cursor,
                next_pages=next_pages,
                received=received,
                persisted=persisted,
                failed=failed,
                details_consulted=details_consulted,
                items_persisted=items_persisted,
                upsert_resource=tray_resource,
            )
            pages = next_pages
            persisted = next_persisted
            items_persisted = next_items_persisted
            committed_cursor = checkpoint_cursor
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        else:
            error = (
                f"Limite de {MAX_PAGES} páginas; rode sync incremental para continuar"
            )
            snapshot = await asyncio.to_thread(
                _finish_sync_run,
                run_id,
                lease_token,
                resource,
                status="partial",
                pages=pages,
                received=received,
                persisted=persisted,
                failed=failed,
                cursor_after=committed_cursor,
                details_consulted=details_consulted,
                items_persisted=items_persisted,
                started_at=started_at,
                error=error,
            )
            log.warning(
                "Sync %s partial after %s pages (%s records)",
                resource,
                MAX_PAGES,
                persisted,
            )
            return {**snapshot, "records": persisted, "status": "partial"}

        if hydrate_details and resource in {"orders", ORDER_HISTORY_RESOURCE}:
            details_consulted += await _backfill_missing_order_details()

        snapshot = await asyncio.to_thread(
            _finish_sync_run,
            run_id,
            lease_token,
            resource,
            status="success",
            pages=pages,
            received=received,
            persisted=persisted,
            failed=failed,
            cursor_after=committed_cursor,
            details_consulted=details_consulted,
            items_persisted=items_persisted,
            started_at=started_at,
            error=None,
        )
        return {
            "resource": resource,
            "records": persisted,
            "cursor": snapshot["cursor"],
            "status": "success",
            "runId": run_id,
        }
    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        # Network blips / Render cold starts — keep cursor and allow auto-resume
        source_exc = exc.first_error if isinstance(exc, OrderDetailBatchError) else exc
        unavailable = (
            tray_resource in OPTIONAL_CATALOG_RESOURCES
            and isinstance(source_exc, HTTPException)
            and source_exc.status_code in {403, 404}
        )
        if unavailable:
            snapshot = await asyncio.to_thread(
                _finish_sync_run,
                run_id,
                lease_token,
                resource,
                status="unavailable",
                pages=pages,
                received=received,
                persisted=persisted,
                failed=0,
                cursor_after=committed_cursor,
                details_consulted=details_consulted,
                items_persisted=items_persisted,
                started_at=started_at,
                error=str(detail)[:1000],
            )
            log.warning(
                "Sync %s unavailable in the connected Tray account",
                resource,
            )
            return {
                **snapshot,
                "records": persisted,
                "status": "unavailable",
                "error": str(detail),
            }
        transient = isinstance(source_exc, HTTPException) and (
            "inacessível" in str(source_exc.detail).lower()
            or source_exc.status_code in {409, 429, 502, 503}
        )
        status = "interrupted" if transient else "error"
        failed = max(failed, received - persisted)
        await asyncio.to_thread(
            _finish_sync_run,
            run_id,
            lease_token,
            resource,
            status=status,
            pages=pages,
            received=received,
            persisted=persisted,
            failed=failed,
            cursor_after=committed_cursor,
            details_consulted=details_consulted,
            items_persisted=items_persisted,
            started_at=started_at,
            error=str(detail)[:1000],
        )
        if isinstance(source_exc, HTTPException) and source_exc.status_code == 409:
            log.warning("Sync %s cancelled by operator", resource)
        else:
            log.exception("Sync failed for %s", resource)
        if raise_http:
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(502, f"Sync {resource}: {detail}") from exc
        return {
            "resource": resource,
            "status": status,
            "error": str(detail),
            "statusCode": (
                source_exc.status_code
                if isinstance(source_exc, HTTPException)
                else None
            ),
        }
    finally:
        heartbeat_task.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat_task


def _operator_cancelled(result: dict) -> bool:
    if result.get("statusCode") == 409:
        return True
    error = str(result.get("error") or "").lower()
    return "interrompida pelo operador" in error


def _should_stop_pipeline(result: dict) -> bool:
    if result.get("status") == "running":
        return True
    return result.get("status") == "interrupted" and _operator_cancelled(result)


async def _pause_after_resource(result: dict, *, last: bool) -> None:
    if last:
        return
    if result.get("status") == "interrupted":
        log.warning(
            "Sync %s interrupted; waiting %ss before the next resource",
            result.get("resource"),
            RATE_LIMIT_PAUSE_SECONDS,
        )
        await asyncio.sleep(RATE_LIMIT_PAUSE_SECONDS)
        return
    await asyncio.sleep(RESOURCE_PAUSE_SECONDS)


async def _run_resource_sequence(
    resources: tuple[str, ...], full: bool, store: str | None = None
) -> list[dict]:
    results = []
    total = len(resources)
    for index, resource in enumerate(resources):
        result = await sync_resource(resource, full, raise_http=False, store=store)
        results.append(result)
        if _should_stop_pipeline(result):
            log.warning(
                "Stopping Tray pipeline after %s on %s",
                result.get("status"),
                resource,
            )
            break
        await _pause_after_resource(result, last=index + 1 == total)
    return results


async def _run_for_every_store(
    resources: tuple[str, ...],
    full: bool,
    *,
    extra_first: bool = False,
    extra_resources: tuple[str, ...] | None = None,
) -> list[dict]:
    token = _extra_stores_ctx.set(tuple(_resolve_extra_stores()))
    try:
        extra_sequence = extra_resources or resources

        async def run_extra() -> list[dict]:
            results: list[dict] = []
            for store in extra_store_codes():
                results.extend(
                    await _run_resource_sequence(extra_sequence, full, store=store)
                )
            return results

        if extra_first:
            extra_results = await run_extra()
            primary = await _run_resource_sequence(resources, full)
            return extra_results + primary
        primary = await _run_resource_sequence(resources, full)
        return primary + await run_extra()
    finally:
        _extra_stores_ctx.reset(token)


async def sync_all(full=False, *, raise_http=True):
    results = await _run_for_every_store(SYNC_RESOURCES, full)
    if raise_http and results and all(r.get("status") == "error" for r in results):
        raise HTTPException(502, {"message": "Sync falhou", "results": results})
    return results


async def sync_orders_job():
    from app import history

    if await asyncio.to_thread(history.pending):
        result = await history.resume()
        if result.get("status") not in {"idle", "quota_wait"}:
            token = _extra_stores_ctx.set(tuple(_resolve_extra_stores()))
            try:
                for store in extra_store_codes():
                    await _run_resource_sequence(
                        EXTRA_STORE_ORDER_RESOURCES, False, store=store
                    )
            finally:
                _extra_stores_ctx.reset(token)
            return result
    await _run_for_every_store(
        ORDER_SYNC_RESOURCES,
        False,
        extra_first=True,
        extra_resources=EXTRA_STORE_ORDER_RESOURCES,
    )


async def sync_catalog_job():
    await _run_for_every_store(CATALOG_RESOURCES, False)


def prepare_order_history_sync(
    start_date: str,
    end_date: str,
    *,
    reset: bool = False,
) -> dict:
    """Create or resume a date-bounded historical order checkpoint."""
    initial_cursor = order_history_cursor(start_date, end_date)
    range_marker = f":{start_date}|{end_date}|"
    with SessionLocal() as db:
        _acquire_sync_coordination_lock(db)
        state = db.get(SyncState, ORDER_HISTORY_RESOURCE)
        if state is None:
            state = SyncState(resource=ORDER_HISTORY_RESOURCE)
            db.add(state)
            db.flush()
        if _lease_is_active(state, datetime.now(timezone.utc)):
            return {"status": "running", "cursor": state.cursor}
        same_range = bool(state.cursor and range_marker in state.cursor)
        if reset or not same_range or state.status == "success":
            state.cursor = initial_cursor
            state.records = 0
        state.status = "interrupted" if same_range and not reset else "never"
        state.error = None
        state.lease_token = None
        state.heartbeat_at = None
        db.add(state)
        db.commit()
        return {"status": state.status, "cursor": state.cursor}


def reset_sync_checkpoint(resource: str) -> None:
    """Reset one idle resource so its next run starts at the first Tray page."""
    with SessionLocal() as db:
        _acquire_sync_coordination_lock(db)
        state = db.get(SyncState, resource)
        if state is None:
            state = SyncState(resource=resource)
        if _lease_is_active(state, datetime.now(timezone.utc)):
            raise RuntimeError(f"Sincronização de {resource} está em andamento")
        state.cursor = None
        state.records = 0
        state.status = "never"
        state.error = None
        state.lease_token = None
        state.heartbeat_at = None
        db.add(state)
        db.commit()
