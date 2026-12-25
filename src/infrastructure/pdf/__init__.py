"""M3-b1 local PDF pagination and rendering.

This package turns **uploaded PDF bytes into ordered synthetic pages**. It deliberately
stops at pure capability: nothing here speaks HTTP, nothing writes to the database or to
the storage root. Wiring it into a request belongs to a composition layer, which keeps
these decisions independently testable.

The renderer is intentionally a thin wrapper around the measured behaviour of PDFium
rather than a re-implementation of PDF semantics. Every non-obvious fact below was
measured in this repository (see the evidence logs), not assumed from documentation.
"""
