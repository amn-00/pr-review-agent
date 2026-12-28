FROM python:3.12-slim
RUN pip install -q pytest==8.4.2 markdown-it-py==3.0.0 pygments==2.19.2 "attrs>=21.4" typing-extensions importlib-metadata
# Tests compare exact highlighted output. The repo's lock moved to these versions in 2026-11.
RUN pip install -q --no-deps --target /opt/new markdown-it-py==4.2.0 pygments==2.21.0
# If the setup command links a folder at /tmp/deps, its packages replace the installed ones.
RUN echo "import os, sys; os.path.isdir('/tmp/deps') and sys.path.insert(0, '/tmp/deps')" > /usr/local/lib/python3.12/site-packages/deps.pth
