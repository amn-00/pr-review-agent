FROM python:3.12-slim
RUN pip install -q pytest==9.2.0 pytest-asyncio==1.5.0 pytest-mock==3.17.0 pytest-timeout==2.4.0 pytest-xdist pytest-cov covdefaults coverage virtualenv==21.19.0 typing-extensions
# An old release that newer tests use to check the lock still works with it.
RUN pip install -q --no-deps --target /opt/filelock-3.20.0 filelock==3.20.0
ENV FILELOCK_OLD_CLIENT_PATH=/opt/filelock-3.20.0
