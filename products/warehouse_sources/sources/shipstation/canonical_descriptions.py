"""Canonical, documentation-sourced descriptions for ShipStation endpoints and columns.

Sources: https://www.shipstation.com/docs/api/ and
https://github.com/shipstation/mcp-shipstation-api/blob/master/openapi.yaml.
The keys match the version-specific resource names in settings.py.
ShipStation v1 returns DateTime values in US Pacific time. API v2 uses UTC.
Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "users": {
        "description": "A user of the ShipStation account.",
        "docs_url": "https://www.shipstation.com/docs/api/users/list/",
        "columns": {
            "userId": "Unique identifier for the user in API v1.",
            "user_id": "Unique identifier for the user in API v2.",
            "userName": "Username in API v1.",
            "username": "Username in API v2.",
            "name": "Full name of the user.",
        },
    },
    "services": {
        "description": "A shipping service available from a carrier connected to the account.",
        "docs_url": "https://www.shipstation.com/docs/api/carriers/list-services/",
        "columns": {
            "carrierCode": "Code of the carrier in API v1.",
            "carrier_id": "Identifier of the carrier in API v2.",
            "code": "Service code in API v1.",
            "service_code": "Service code in API v2.",
            "name": "Name of the shipping service.",
        },
    },
    "packages": {
        "description": "A package type supported by a carrier connected to the account.",
        "docs_url": "https://www.shipstation.com/docs/api/carriers/list-packages/",
        "columns": {
            "carrierCode": "Code of the carrier in API v1.",
            "carrier_id": "Identifier of the carrier in API v2.",
            "code": "Package code in API v1.",
            "package_code": "Package code in API v2.",
            "name": "Name of the package type.",
        },
    },
    "marketplaces": {
        "description": "A marketplace that can connect to ShipStation through API v1.",
        "docs_url": "https://www.shipstation.com/docs/api/stores/list-marketplaces/",
        "columns": {
            "marketplaceId": "Unique identifier for the marketplace.",
            "name": "Name of the marketplace.",
        },
    },
    "orders": {
        "description": "A customer order imported from a connected selling channel and managed in ShipStation.",
        "docs_url": "https://www.shipstation.com/docs/api/orders/list-orders/",
        "columns": {
            "orderId": "Unique system-generated identifier for the order.",
            "orderNumber": "User-facing order number from the selling channel.",
            "orderKey": "Unique key used to reference the order across systems.",
            "orderStatus": "Status of the order (e.g. awaiting_shipment, shipped, cancelled).",
            "orderDate": "Date the order was placed.",
            "createDate": "Date the order was created in ShipStation.",
            "modifyDate": "Date the order was last modified in ShipStation.",
            "shipDate": "Date the order was shipped.",
            "customerId": "ID of the customer who placed the order.",
            "customerEmail": "Email address of the customer.",
            "orderTotal": "Total monetary value of the order.",
            "amountPaid": "Amount the customer has paid for the order.",
            "shippingAmount": "Shipping amount charged for the order.",
            "storeId": "ID of the store (selling channel) the order came from.",
            "billTo": "Billing address for the order.",
            "shipTo": "Shipping address for the order.",
            "items": "Line items included in the order.",
        },
    },
    "shipments": {
        "description": "A shipment created in ShipStation for an order, including tracking and cost details.",
        "docs_url": "https://www.shipstation.com/docs/api/shipments/list/",
        "columns": {
            "shipmentId": "Unique identifier for the shipment.",
            "orderId": "ID of the order this shipment fulfills.",
            "orderNumber": "Order number associated with the shipment.",
            "createDate": "Date the shipment was created.",
            "shipDate": "Date the shipment was shipped.",
            "trackingNumber": "Carrier tracking number for the shipment.",
            "carrierCode": "Code identifying the shipping carrier.",
            "serviceCode": "Code identifying the shipping service used.",
            "shipmentCost": "Cost of the shipment.",
            "voided": "Whether the shipment label was voided.",
            "customerEmail": "Email address of the customer.",
            "shipTo": "Destination shipping address.",
            "weight": "Weight of the shipment.",
        },
    },
    "fulfillments": {
        "description": "A fulfillment record for an order shipped outside ShipStation (e.g. by a third party).",
        "docs_url": "https://www.shipstation.com/docs/api/fulfillments/list/",
        "columns": {
            "fulfillmentId": "Unique identifier for the fulfillment.",
            "orderId": "ID of the order this fulfillment relates to.",
            "orderNumber": "Order number associated with the fulfillment.",
            "createDate": "Date the fulfillment was created.",
            "shipDate": "Date the fulfillment was shipped.",
            "trackingNumber": "Carrier tracking number for the fulfillment.",
            "carrierCode": "Code identifying the shipping carrier.",
            "fulfillmentProviderCode": "Code identifying the fulfillment provider.",
            "voided": "Whether the fulfillment was voided.",
            "customerEmail": "Email address of the customer.",
            "shipTo": "Destination shipping address.",
        },
    },
    "products": {
        "description": "A product in the ShipStation catalog, used on order line items.",
        # New connections use v2, so the public catalog links the v2 reference.
        "docs_url": "https://docs.shipstation.com/apis/openapi/products/listproducts",
        "columns": {
            "productId": "Unique identifier for the product.",
            "sku": "Stock keeping unit identifying the product.",
            "name": "Name of the product.",
            "price": "Price of the product.",
            "weightOz": "Weight of the product in ounces.",
            "active": "Whether the product is active.",
            "createDate": "Date the product was created.",
            "modifyDate": "Date the product was last modified.",
            "product_id": "Unique identifier for the product in API v2.",
            "fulfillment_sku": "Fulfillment SKU of the product in API v2.",
            "create_date": "Date the product was created in API v2.",
            "modify_date": "Date the product was last modified in API v2.",
            "product_category": "Category of the product in API v2.",
        },
    },
    "inventory": {
        "description": "Stock levels of a SKU at one inventory location (API v2).",
        "docs_url": "https://docs.shipstation.com/apis/openapi/inventory/getinventorylevels",
        "columns": {
            "sku": "Stock keeping unit of the inventory.",
            "on_hand": "Quantity of the SKU on hand at the location.",
            "allocated": "Quantity of the SKU allocated to orders.",
            "available": "Quantity of the SKU available to allocate.",
            "average_cost": "Average cost of the SKU, with amount and currency.",
            "inventory_warehouse_id": "ID of the inventory warehouse that holds the stock.",
            "inventory_location_id": "ID of the inventory location that holds the stock.",
        },
    },
    "inventory_warehouses": {
        "description": "A warehouse that holds inventory (API v2). It is separate from the ship-from warehouses.",
        "docs_url": "https://docs.shipstation.com/apis/openapi/inventory/getinventorywarehouses",
        "columns": {
            "inventory_warehouse_id": "Unique identifier for the inventory warehouse.",
            "name": "Name of the inventory warehouse.",
            "created_at": "Date the inventory warehouse was created.",
            "updated_at": "Date the inventory warehouse was last updated.",
        },
    },
    "inventory_locations": {
        "description": "A bin or shelf location inside an inventory warehouse (API v2).",
        "docs_url": "https://docs.shipstation.com/apis/openapi/inventory/listinventorylocations",
        "columns": {
            "inventory_location_id": "Unique identifier for the inventory location.",
            "name": "Name of the inventory location.",
            "inventory_warehouse_id": "ID of the inventory warehouse that the location belongs to.",
            "barcode": "Barcode label of the location, used to pick and pack.",
            "created_at": "Date the inventory location was created.",
            "updated_at": "Date the inventory location was last updated.",
        },
    },
    "customers": {
        "description": "A customer record aggregated from orders in ShipStation.",
        "docs_url": "https://www.shipstation.com/docs/api/customers/list/",
        "columns": {
            "customerId": "Unique identifier for the customer.",
            "name": "Name of the customer.",
            "email": "Email address of the customer.",
            "addressVerified": "Whether the customer's address has been verified.",
            "createDate": "Date the customer record was created.",
            "modifyDate": "Date the customer record was last modified.",
            "city": "City portion of the customer's address.",
            "countryCode": "Country code of the customer's address.",
        },
    },
    "stores": {
        "description": "A connected selling channel (store) that orders are imported from.",
        "docs_url": "https://www.shipstation.com/docs/api/stores/list/",
        "columns": {
            "storeId": "Unique identifier for the store.",
            "storeName": "Name of the store.",
            "marketplaceId": "ID of the marketplace the store belongs to.",
            "marketplaceName": "Name of the marketplace the store belongs to.",
            "active": "Whether the store is active.",
            "createDate": "Date the store connection was created.",
            "modifyDate": "Date the store connection was last modified.",
        },
    },
    "warehouses": {
        "description": "A ship-from location (warehouse) configured in ShipStation.",
        "docs_url": "https://www.shipstation.com/docs/api/warehouses/list/",
        "columns": {
            "warehouseId": "Unique identifier for the warehouse.",
            "warehouseName": "Name of the warehouse.",
            "originAddress": "Origin (ship-from) address of the warehouse.",
            "returnAddress": "Return address associated with the warehouse.",
            "isDefault": "Whether this is the default warehouse.",
            "createDate": "Date the warehouse was created.",
        },
    },
}
