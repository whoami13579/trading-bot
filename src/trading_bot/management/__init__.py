"""Frontend-independent management: sanitized status, events and local history.

The trading process publishes a versioned status snapshot and structured events
(``schema``) through a bounded, non-blocking publisher (``publisher``) to a private
per-instance SQLite store (``store``). Separate local processes read that store
through the typed management interface (``interface``) without credentials or broker
requests; ``tb-manage`` is one such reader. Frontends such as a Discord service or a
dashboard build on the interface, never on the execution engine.

Nothing in this package imports broker, credential or order-capable modules, and
nothing here can submit, modify or cancel an order. See docs/management.md.
"""
