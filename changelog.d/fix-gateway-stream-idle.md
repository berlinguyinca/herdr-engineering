### Fixed: prevent quiet HTTP streams from ending as successful responses

Rewritten HTTP and TLS responses use a separate idle budget of 300 seconds, configurable with HERDR_GATEWAY_BODY_TIMEOUT. A stalled body now resets the client TCP connection. Ordinary EOF, upgrade and plain TCP behavior is unchanged.
