# Tests start one process per CPU of the host, which runs out of memory. Python 3.13 is the first
# that lets PYTHON_CPU_COUNT limit it.
FROM python:3.13-slim
RUN pip install -q pytest==8.4.2 duckdb==2.0.1 pandas==2.3.3 numpy==2.5.5 python-dateutil pytz typing_extensions setuptools
# The malloc settings return freed memory sooner, to stay under 1 GB. sqlglot.json leaves out
# test_max_nodes, which needs 1.7 GB on its own.
ENV PYTHON_CPU_COUNT=2 MALLOC_ARENA_MAX=2 MALLOC_TRIM_THRESHOLD_=100000
