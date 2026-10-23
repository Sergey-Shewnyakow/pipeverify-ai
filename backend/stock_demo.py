"""Reference stock ledger: source-driven balances, no fixture-specific totals."""

from __future__ import annotations

from .models import (
    Aggregate, Column, ContractProvenance, CrossStageContract, Derive, Filter,
    Group, Join, LocalContract, PipelineSpec, Read, Requirement, Schema,
    Select, Source, StockRelation, Target,
)


STOCK_FAULTS = ("wrong_sign", "wrong_join", "missing_category", "wrong_grouping")


def stock_pipeline(fault: str | None = None) -> PipelineSpec:
    if fault not in (None, *STOCK_FAULTS):
        raise ValueError(f"unknown stock fault: {fault}")
    products = Schema(columns=[Column(name="product_id", type="integer"),
                               Column(name="product_name", type="text")], grain=["product_id"])
    movements = Schema(columns=[Column(name="movement_id", type="integer"),
                                Column(name="product_id", type="integer"),
                                Column(name="movement_type", type="text"),
                                Column(name="quantity", type="integer")], grain=["movement_id"])
    receipt_key = "movement_id" if fault == "wrong_grouping" else "product_id"
    receipts = Schema(columns=[Column(name=receipt_key, type="integer"),
                               Column(name="received_quantity", type="integer")], grain=[receipt_key])
    shipments = Schema(columns=[Column(name="product_id", type="integer"),
                                Column(name="shipped_quantity", type="integer")], grain=["product_id"])
    joined_receipts = Schema(columns=products.columns + [
        *([Column(name="movement_id", type="integer", nullable=True)]
          if fault == "wrong_grouping" else []),
        Column(name="received_quantity", type="integer", nullable=True),
    ], grain=["product_id"])
    joined_shipments = Schema(columns=joined_receipts.columns + [
        Column(name="shipped_quantity", type="integer", nullable=True),
    ], grain=["product_id"])
    calculated = Schema(columns=joined_shipments.columns + [
        Column(name="balance", type="integer"),
    ], grain=["product_id"])
    result = Schema(columns=[products.columns[0], products.columns[1],
                             Column(name="balance", type="integer")], grain=["product_id"])
    user = ContractProvenance(
        origin="user", status="confirmed", confirmed_by="user",
        evidence="Stock requirement: receipt increases and shipment decreases balance per product",
    )
    fixture = ContractProvenance(
        origin="dataset", status="confirmed", confirmed_by="dataset",
        evidence="Stock CSV metadata declares product_id and movement_id as unique identifiers",
    )
    relation = StockRelation(
        products_source="products", movements_source="stock_movements",
        product_key="product_id", movement_key="movement_id",
        type_column="movement_type", receipt_value="receipt",
        shipment_value="shipment", quantity_column="quantity",
        receipt_total_column="received_quantity", shipment_total_column="shipped_quantity",
        result_product_column="product_id", result_balance_column="balance",
        probe_quantity=7,
    )
    return PipelineSpec(
        format_version="1.0", id=f"stock_balance_{fault or 'correct'}_v1",
        sources=[Source(id="products", file="products.csv", input_schema=products),
                 Source(id="stock_movements", file="stock_movements.csv",
                        input_schema=movements)],
        requirements=[
            Requirement(id="movement_types", text="Only receipt and shipment are valid movement types"),
            Requirement(id="stock_formula", text="Balance is receipt quantity minus shipment quantity"),
            Requirement(id="product_grain", text="Return one balance for every product, including products without movements"),
        ],
        operations=[
            Read(id="read_products", inputs=["products"], output_schema=products),
            Read(id="read_movements", inputs=["stock_movements"], output_schema=movements),
            Filter(id="receipts", inputs=["read_movements"], output_schema=movements,
                   requirement_ids=["movement_types"], column="movement_type", equals="receipt"),
            Filter(id="shipments", inputs=["read_movements"], output_schema=movements,
                   requirement_ids=["movement_types"], column="movement_type",
                   equals="receipt" if fault == "missing_category" else "shipment"),
            Group(id="receipt_totals", inputs=["receipts"], output_schema=receipts,
                  requirement_ids=["stock_formula"], by=[receipt_key],
                  aggregates=[Aggregate(function="sum", column="quantity", alias="received_quantity")]),
            Group(id="shipment_totals", inputs=["shipments"], output_schema=shipments,
                  requirement_ids=["stock_formula"], by=["product_id"],
                  aggregates=[Aggregate(function="sum", column="quantity", alias="shipped_quantity")]),
            Join(id="products_with_receipts", inputs=["read_products", "receipt_totals"],
                 output_schema=joined_receipts, requirement_ids=["product_grain"], how="left",
                 left_on="product_id", right_on=receipt_key),
            Join(id="products_with_movements", inputs=["products_with_receipts", "shipment_totals"],
                 output_schema=joined_shipments, requirement_ids=["product_grain"], how="left",
                 left_on="received_quantity" if fault == "wrong_join" else "product_id",
                 right_on="product_id"),
            Derive(id="calculate_balance", inputs=["products_with_movements"],
                   output_schema=calculated, requirement_ids=["stock_formula"],
                   name="balance", null_as_zero=True,
                   subtract=("shipped_quantity", "received_quantity") if fault == "wrong_sign"
                   else ("received_quantity", "shipped_quantity")),
            Select(id="stock_result", inputs=["calculate_balance"], output_schema=result,
                   requirement_ids=["product_grain"],
                   columns=["product_id", "product_name", "balance"]),
        ],
        target=Target(id="stock_output", operation_id="stock_result", output_schema=result),
        contracts=[
            LocalContract(id="product_key_unique", rule="unique", target="products",
                          related_nodes=["products"], requirement_ids=["product_grain"],
                          column="product_id", provenance=fixture),
            LocalContract(id="movement_key_unique", rule="unique", target="stock_movements",
                          related_nodes=["stock_movements"], requirement_ids=["stock_formula"],
                          column="movement_id", provenance=fixture),
            LocalContract(id="movement_type_allowed", rule="allowed_values", target="stock_movements",
                          related_nodes=["stock_movements"], requirement_ids=["movement_types"],
                          column="movement_type", values=["receipt", "shipment"], provenance=user),
            LocalContract(id="movement_quantity_present", rule="non_null", target="stock_movements",
                          related_nodes=["stock_movements"], requirement_ids=["stock_formula"],
                          column="quantity", provenance=user),
            CrossStageContract(id="stock_balance", scope="cross_stage", rule="stock_balance",
                               target="stock_result", related_nodes=["products", "stock_movements", "stock_result"],
                               requirement_ids=["movement_types", "stock_formula", "product_grain"],
                               relation=relation, provenance=user),
            CrossStageContract(id="receipt_increase", scope="metamorphic", rule="receipt_increase",
                               target="stock_result", related_nodes=["products", "stock_movements", "stock_result"],
                               requirement_ids=["stock_formula"], relation=relation, provenance=user),
            CrossStageContract(id="shipment_decrease", scope="metamorphic", rule="shipment_decrease",
                               target="stock_result", related_nodes=["products", "stock_movements", "stock_result"],
                               requirement_ids=["stock_formula"], relation=relation, provenance=user),
        ],
    )
