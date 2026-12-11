"""Data sources: one module per provider (Finviz, SEC/FDA, StockTwits, X, Reddit).

Every module turns a provider's response into the plain dicts the page reads,
and reports problems as sources.web.SourceError with a message fit to show.
"""
