from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "contacts": {
        "description": "Contacts and their profile, subscription status, and custom fields.",
        "docs_url": "https://developers.kajabi.com/api-reference/contacts/list-contacts",
        "columns": {
            "id": "Kajabi contact ID.",
            "email": "Contact email address.",
            "subscribed": "Whether the contact subscribes to marketing emails.",
            "created_at": "Time when Kajabi created the contact.",
            "relationships": "Links to the contact's site, customer, tags, and offers.",
        },
    },
    "customers": {
        "description": "Customer profiles, activity, and total revenue.",
        "docs_url": "https://developers.kajabi.com/api-reference/customers/list-customers",
        "columns": {
            "id": "Kajabi customer ID.",
            "email": "Customer email address.",
            "net_revenue": "Customer net revenue.",
            "relationships": "Links to the customer's contact, site, offers, and products.",
        },
    },
    "purchases": {
        "description": "Offer purchases with payment amounts, attribution, and access status.",
        "docs_url": "https://developers.kajabi.com/api-reference/purchases/list-purchases",
        "columns": {
            "id": "Kajabi purchase ID.",
            "amount_in_cents": "Purchase amount in cents.",
            "currency": "Purchase currency.",
            "coupon_code": "Coupon code used for the purchase.",
            "source": "Purchase source.",
            "referrer": "Purchase referrer.",
            "deactivated_at": "Time when Kajabi deactivated purchase access.",
        },
    },
    "offers": {
        "description": "Offers with prices, payment types, and checkout URLs.",
        "docs_url": "https://developers.kajabi.com/api-reference/offers/list-offers",
        "columns": {"id": "Kajabi offer ID.", "price_in_cents": "Offer price in cents.", "currency": "Offer currency."},
    },
    "products": {
        "description": "Products that can be granted to contacts, excluding archived products.",
        "docs_url": "https://developers.kajabi.com/api-reference/products/list-products",
        "columns": {
            "id": "Kajabi product ID.",
            "title": "Product title.",
            "publish_status": "Product publication status.",
        },
    },
    "courses": {
        "description": "Course titles, descriptions, and thumbnails.",
        "docs_url": "https://developers.kajabi.com/api-reference/courses/list-courses",
        "columns": {"id": "Kajabi course ID.", "title": "Course title."},
    },
    "orders": {
        "description": "Orders with totals, discounts, taxes, and fulfillment status.",
        "docs_url": "https://developers.kajabi.com/api-reference/orders/list-orders",
        "columns": {
            "id": "Kajabi order ID.",
            "order_number": "Order number.",
            "total_price_in_cents": "Order total in cents.",
        },
    },
    "order_items": {
        "description": "Order items with quantities, prices, discounts, and taxes.",
        "docs_url": "https://developers.kajabi.com/api-reference/orders/list-order-items",
        "columns": {
            "id": "Kajabi order item ID.",
            "quantity": "Item quantity.",
            "relationships": "Links to the order and purchased item.",
        },
    },
    "transactions": {
        "description": "Payment transactions with amounts, currencies, and payment states.",
        "docs_url": "https://developers.kajabi.com/api-reference/transactions/list-transactions",
        "columns": {
            "id": "Kajabi transaction ID.",
            "amount_in_cents": "Transaction amount in cents.",
            "state": "Transaction payment state.",
            "relationships": "Links to the customer and purchases covered by this transaction.",
        },
    },
    "contact_tags": {
        "description": "Tags available for contacts on the selected site.",
        "docs_url": "https://developers.kajabi.com/api-reference/contact-tags/list-contact-tags",
        "columns": {"id": "Kajabi contact tag ID.", "name": "Tag name."},
    },
    "contact_offers": {
        "description": "Offers granted to each contact on the selected site.",
        "docs_url": "https://developers.kajabi.com/api-reference/contacts/list-contacts-offers",
        "columns": {"contact_id": "Kajabi contact ID.", "id": "Kajabi offer ID."},
    },
    "customer_offers": {
        "description": "Offers granted to each customer on the selected site.",
        "docs_url": "https://developers.kajabi.com/api-reference/customers/list-customers-offers",
        "columns": {"customer_id": "Kajabi customer ID.", "id": "Kajabi offer ID."},
    },
    "contact_taggings": {
        "description": "Tags assigned to each contact on the selected site.",
        "docs_url": "https://developers.kajabi.com/api-reference/contacts/list-contacts-tags",
        "columns": {"contact_id": "Kajabi contact ID.", "id": "Kajabi contact tag ID."},
    },
    "offer_products": {
        "description": "Products and courses that each offer grants.",
        "docs_url": "https://developers.kajabi.com/api-reference/offers/list-offers-products",
        "columns": {"offer_id": "Kajabi offer ID.", "id": "Kajabi product ID.", "type": "Related resource type."},
    },
    "forms": {
        "description": "Lead capture forms on the selected site.",
        "docs_url": "https://developers.kajabi.com/api-reference/forms/list-forms",
        "columns": {
            "id": "Kajabi form ID.",
            "title": "Form title.",
            "default": "Whether the form is the site's default form.",
            "url": "Public URL of the form.",
            "created_at": "Time when Kajabi created the form.",
            "relationships": "Links to the form's site, offer, and fields.",
        },
    },
    "form_submissions": {
        "description": "Submissions to the site's lead capture forms.",
        "docs_url": "https://developers.kajabi.com/api-reference/forms/list-form-submissions",
        "columns": {
            "id": "Kajabi form submission ID.",
            "name": "Name of the person who submitted the form.",
            "email": "Email address of the person who submitted the form.",
            "phone_number": "Phone number from the submission.",
            "relationships": "Links to the submission's site and form.",
        },
    },
    "payouts": {
        "description": "Kajabi Payments payouts to the site owner's bank account.",
        "docs_url": "https://developers.kajabi.com/api-reference/kajabi-payments-payouts/list-payouts",
        "columns": {
            "id": "Kajabi payout ID.",
            "status": "Payout status, such as pending, in transit, paid, failed, or canceled.",
            "amount": "Payout amount in the payout currency.",
            "currency": "Payout currency.",
            "initiated_date": "Time in UTC when Kajabi created the payout.",
            "estimated_arrival_date": "Expected time in UTC when the payout reaches the bank.",
            "bank_account": "Bank account that receives the payout.",
        },
    },
    "contact_notes": {
        "description": "Notes that team members write on contacts of the selected site.",
        "docs_url": "https://developers.kajabi.com/api-reference/contact-notes/list-contact-notes",
        "columns": {
            "id": "Kajabi contact note ID.",
            "body": "Text of the note.",
            "created_at": "Time when Kajabi created the note.",
            "updated_at": "Time when the note last changed.",
            "relationships": "Link to the contact that the note is about.",
        },
    },
    "custom_fields": {
        "description": "Custom contact field definitions on the selected site.",
        "docs_url": "https://developers.kajabi.com/api-reference/custom-fields/list-custom-fields",
        "columns": {
            "id": "Kajabi custom field ID.",
            "title": "Custom field title.",
            "handle": "Key of the field on a contact, such as custom_1.",
            "type": "Custom field type, such as TextField.",
            "required": "Whether the custom field is required.",
            "relationships": "Link to the custom field's site.",
        },
    },
    "sites": {
        "description": "Sites that the API key can access.",
        "docs_url": "https://developers.kajabi.com/api-reference/sites/list-sites",
        "columns": {
            "id": "Kajabi site ID.",
            "title": "Site title.",
            "subdomain": "Site subdomain.",
            "created_at": "Time when Kajabi created the site.",
            "updated_at": "Time when the site last changed.",
        },
    },
}
