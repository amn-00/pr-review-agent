FROM python:3.12-slim
RUN pip install -q "pytest>=8.4.2,<9" cryptography==51.0.1 typing_extensions
