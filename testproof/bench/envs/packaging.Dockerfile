FROM python:3.12-slim
RUN pip install -q pytest==8.4.2 pretend hypothesis tomli tomli_w typing_extensions
