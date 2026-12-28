FROM python:3.12-slim
RUN pip install -q pytest==9.0.3 pytest-xdist==3.8.0 click==8.3.1 rich==14.3.3 shellingham typing-extensions annotated-doc "pydantic[email]>=2.5.3" "coverage[toml]==7.13.1"
# typer reaches into click, so older commits need the click of their time (see the setup command).
RUN pip install -q --target /opt/click-8.1 click==8.1.8 && pip install -q --target /opt/click-8.2 click==8.2.1
# As in the repo's scripts/test.sh.
ENV TERMINAL_WIDTH=3000 _TYPER_FORCE_DISABLE_TERMINAL=1 _TYPER_RUN_INSTALL_COMPLETION_TESTS=1
# If the setup command links a folder at /tmp/deps, its packages replace the installed ones.
RUN echo "import os, sys; os.path.isdir('/tmp/deps') and sys.path.insert(0, '/tmp/deps')" > /usr/local/lib/python3.12/site-packages/deps.pth
# Many tests start `coverage run`; its default tracer more than doubles the suite's time.
ENV COVERAGE_CORE=sysmon
