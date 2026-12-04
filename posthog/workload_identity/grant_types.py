# The RFC 8693 grant type a workload sends to the OAuth token endpoint. It lives apart from `token_exchange`, which
# imports the OAuth package, so the OAuth metadata can name it without importing the exchange.
TOKEN_EXCHANGE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
