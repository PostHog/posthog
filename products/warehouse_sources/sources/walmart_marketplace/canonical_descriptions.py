from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "orders": {
        "description": "Purchase orders placed with the seller on Walmart Marketplace, for every fulfillment type. Covers the last 180 days.",
        "docs_url": "https://developer.walmart.com/us-marketplace/reference/getallorders",
        "columns": {
            "purchaseOrderId": "Walmart-generated purchase order id, unique per seller.",
            "customerOrderId": "Id of the customer order. One customer order can hold several purchase orders.",
            "orderDate": "Date and time the order was placed, as Unix epoch milliseconds.",
            "orderType": "Order type: REGULAR, REPLACEMENT or PREORDER.",
            "shipNode": "The fulfillment node: its type (seller, WFS or 3PL), name and id.",
            "shippingInfo": "Shipping method, estimated ship and delivery dates, and the postal address.",
            "orderLines": "Order lines with item, quantity, charges, taxes, statuses and refunds.",
            "orderSummary": "Order total and subtotals.",
        },
    },
    "returns": {
        "description": "Return orders, with refund amounts and the status of each returned line.",
        "docs_url": "https://developer.walmart.com/us-marketplace/reference/getreturns",
        "columns": {
            "returnOrderId": "Return merchandise authorization (RMA) number.",
            "customerOrderId": "Id of the customer order the return belongs to.",
            "returnOrderDate": "Date and time the return was created.",
            "returnByDate": "Date by which the customer must return the items.",
            "returnType": "Return type, such as REFUND or REPLACEMENT.",
            "refundMode": "How the refund is issued.",
            "totalRefundAmount": "Total amount refunded, with its currency.",
            "returnOrderLines": "Returned lines with purchase order, reason, charges, refunded quantity and status.",
        },
    },
    "reconciliation_report": {
        "description": "Rows of Walmart's payment reconciliation report: sales, refunds, commissions, fees and adjustments per settlement period.",
        "docs_url": "https://developer.walmart.com/us-marketplace/docs/generate-a-reconciliation-report",
        "columns": {
            "report_date": "Date of the reconciliation report the row comes from.",
            "row_number": "Position of the row in its report, counted from 0.",
        },
    },
}
