# Regression tests

Run `pytest -q tests/test_regression.py` against a disposable local PostgreSQL database. The suite checks authorization, financial calculations, payment integrity, and key UI paths. Never point it at production data.
