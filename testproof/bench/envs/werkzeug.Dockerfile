FROM python:3.12-slim
RUN pip install -q markupsafe==3.0.3 cffi cryptography==45.0.7 ephemeral-port-reserve==1.1.4 pytest==8.4.2 pytest-timeout==2.4.0
# The dev server reads werkzeug's version, so its metadata stays, but its code comes from the tree.
# The .pth covers subprocesses that tests start without PYTHONPATH.
RUN pip install -q --no-deps werkzeug==3.1.3 && rm -r /usr/local/lib/python3.12/site-packages/werkzeug && printf '/tmp/w/src\n/tmp/deps\n' > /usr/local/lib/python3.12/site-packages/tree.pth
# The repo moved to watchdog 7 in 2026-11, and older code hangs with it. The setup command links the
# version a commit asks for to /tmp/deps.
RUN pip install -q --target /opt/old watchdog==6.0.0 && pip install -q --target /opt/new watchdog==7.1.0
