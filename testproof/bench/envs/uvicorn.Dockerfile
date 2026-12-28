FROM python:3.12-slim
RUN pip install -q click==8.1.8 h11==0.16.0 typing_extensions httptools==0.8.0 python-dotenv pyyaml uvloop==0.21.0 watchfiles==1.1.1 wsproto==1.2.0 a2wsgi==1.10.10 httpx==0.28.1 httpx2 zttp==0.0.34 trustme==1.2.1 cryptography==45.0.7 pytest==9.0.2 pytest-mock==3.15.1 pytest-xdist==3.8.0 pytest-codspeed
# watchfiles polls when it sees a WSL kernel (Docker on Windows), which is too slow for the tests.
ENV WATCHFILES_FORCE_POLLING=false
# The repo moved off websockets 13.1 in 2026-06 and its tests followed. The setup command links the
# version a commit asks for to /tmp/deps.
RUN pip install -q --target /opt/old websockets==13.1 && pip install -q --target /opt/new websockets==16.1.1 && echo /tmp/deps > /usr/local/lib/python3.12/site-packages/deps.pth
