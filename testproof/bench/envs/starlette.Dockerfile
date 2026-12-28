FROM python:3.12-slim
# anyio 4.13 deprecated names that older commits use, and warnings are errors in the tests.
RUN pip install -q anyio==4.12.1 typing_extensions itsdangerous==2.2.0 jinja2==3.1.6 python-multipart==0.0.32 pyyaml httpx==0.28.1 "httpx2[zstd]==2.16.0" pytest==8.4.2 trio==0.31.0 importlib-metadata blockbuster opentelemetry-sdk
