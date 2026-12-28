FROM python:3.12-slim
RUN pip install -q certifi idna sniffio anyio==4.9.0 httpcore==1.0.9 brotli==1.1.0 zstandard==0.23.0 h2==4.2.0 socksio==1.0.0 click==8.1.8 pygments==2.19.2 rich==13.9.4 chardet==5.2.0 cryptography==45.0.7 trio==0.31.0 trustme==1.2.1 uvicorn==0.34.3 pytest==8.4.1
