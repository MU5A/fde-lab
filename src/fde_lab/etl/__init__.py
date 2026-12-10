"""Day 8: ETL from the simulated legacy claims platform into a hybrid store.

The nightly extracts and their transfer faults are simulated (`source.py`, `channel.py`), and
the embedding is a stand-in, not a language model (`embed.py`). What is real is the loader, its
checks, the two stores, the sync between them, the reconciliation and the search.
"""
