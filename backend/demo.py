"""Versioned, explicit reference scenario for the research prototype."""

from __future__ import annotations

from .models import (
    Aggregate,
    Column,
    ContractProvenance,
    CrossStageContract,
    Derive,
    Filter,
    Group,
    Join,
    LocalContract,
    Pipeline,
    Read,
    Requirement,
    RevenueRelation,
    Schema,
    Source,
    Target,
)


def demo_pipeline(include_paid_filter: bool = True,
                  include_reference_row_count_contract: bool = True) -> Pipeline:
    orders = Schema(columns=[
        Column(name="order_id", type="integer"),
        Column(name="customer_id", type="integer"),
        Column(name="status", type="text"),
    ], grain=["order_id"])
    items = Schema(columns=[
        Column(name="order_id", type="integer"),
        Column(name="product", type="text"),
        Column(name="quantity", type="integer"),
        Column(name="unit_price", type="decimal"),
    ])
    joined = Schema(columns=orders.columns + items.columns[1:])
    priced = Schema(columns=joined.columns + [Column(name="line_amount", type="decimal")])
    result = Schema(columns=[
        Column(name="customer_id", type="integer"),
        Column(name="revenue", type="decimal"),
    ], grain=["customer_id"])
    operations = [
        Read(id="read_orders", inputs=["orders"], output_schema=orders),
        Read(id="read_items", inputs=["order_items"], output_schema=items),
    ]
    order_input = "read_orders"
    if include_paid_filter:
        operations.append(Filter(
            id="paid_orders", inputs=["read_orders"], output_schema=orders,
            requirement_ids=["paid_only"], column="status", equals="paid",
        ))
        order_input = "paid_orders"
    operations.extend([
        Join(
            id="joined_items", inputs=[order_input, "read_items"],
            output_schema=joined, requirement_ids=["paid_only"],
            how="inner", left_on="order_id", right_on="order_id",
        ),
        Derive(
            id="priced_items", inputs=["joined_items"], output_schema=priced,
            requirement_ids=["line_price"], name="line_amount",
            multiply=("quantity", "unit_price"),
        ),
        Group(
            id="customer_revenue", inputs=["priced_items"], output_schema=result,
            requirement_ids=["customer_total"], by=["customer_id"],
            aggregates=[Aggregate(function="sum", column="line_amount", alias="revenue")],
        ),
    ])
    confirmed_user = ContractProvenance(
        origin="user", evidence="Explicit demonstration requirement", status="confirmed",
    )
    confirmed_dataset = ContractProvenance(
        origin="dataset", evidence="Orders fixture declares order_id as a key", status="confirmed",
    )
    relation = RevenueRelation(
        orders_source="orders", items_source="order_items", order_key="order_id",
        customer_column="customer_id", status_column="status", paid_status="paid",
        cancelled_status="cancelled", quantity_column="quantity",
        unit_price_column="unit_price", result_customer_column="customer_id",
        result_revenue_column="revenue", item_label_column="product",
        line_amount_column="line_amount", probe_label="probe",
        probe_quantity=2, probe_unit_price="9999",
    )
    return Pipeline(
        format_version="1.0",
        id="paid_orders_revenue_v1",
        sources=[
            Source(id="orders", file="orders.csv", input_schema=orders),
            Source(id="order_items", file="order_items.csv", input_schema=items),
        ],
        operations=operations,
        target=Target(id="revenue_output", operation_id="customer_revenue", output_schema=result),
        requirements=[
            Requirement(id="paid_only", text="Use only paid orders"),
            Requirement(id="line_price", text="Line price equals quantity times unit_price"),
            Requirement(id="customer_total", text="Sum revenue by customer"),
        ],
        contracts=[
            LocalContract(id="orders_key", rule="unique", target="orders",
                     related_nodes=["orders"], requirement_ids=["paid_only"],
                     column="order_id", provenance=confirmed_dataset),
            LocalContract(id="quantity_present", rule="non_null", target="order_items",
                     related_nodes=["order_items"], requirement_ids=["line_price"],
                     column="quantity", provenance=confirmed_user),
            LocalContract(id="line_amount_present", rule="non_null", target="priced_items",
                     related_nodes=["priced_items"], column="line_amount", provenance=confirmed_user,
                     requirement_ids=["line_price"]),
            *([LocalContract(id="joined_item_count", rule="row_count", target="joined_items",
                     related_nodes=["joined_items"], requirement_ids=["paid_only"],
                     min_rows=3, max_rows=3, provenance=confirmed_dataset)]
              if include_reference_row_count_contract else []),
            CrossStageContract(id="paid_revenue", scope="cross_stage", rule="paid_revenue",
                     target="customer_revenue", related_nodes=["orders", "order_items", "customer_revenue"],
                     relation=relation, provenance=confirmed_user,
                     requirement_ids=["paid_only", "line_price", "customer_total"]),
            CrossStageContract(id="cancelled_order_invariance", scope="metamorphic",
                     rule="cancelled_order_invariance", target="customer_revenue",
                     related_nodes=["orders", "order_items", "customer_revenue"],
                     relation=relation, provenance=confirmed_user,
                     requirement_ids=["paid_only"]),
        ],
    )
