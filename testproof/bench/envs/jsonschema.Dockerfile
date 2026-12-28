FROM python:3.12-slim
# jsonschema itself is only for its metadata: the tests run on the mounted tree.
RUN pip install -q pytest==8.4.2 "jsonschema[format]" jsonpath-ng pip
ENV JSON_SCHEMA_TEST_SUITE=/tmp/w/json
