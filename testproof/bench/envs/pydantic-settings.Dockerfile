FROM python:3.12-slim
RUN pip install -q pydantic==2.14.4 python-dotenv typing-extensions typing-inspection pyyaml tomli azure-keyvault-secrets azure-identity boto3 google-cloud-secret-manager pytest==8.4.2 pytest-examples ruff==0.15.11 black==26.3.1 pytest-mock "moto[secretsmanager,ssm]" "chardet<6"
# ruff 0.16 checks more by default, which fails older docs examples.
# pydantic-settings uses pydantic's internals, and warnings are errors in its tests, so each commit
# needs the pydantic of its time. The setup command picks one from the commit's uv.lock.
RUN for v in 2.10.6 2.11.9 2.12.5 2.13.5; do pip install -q --target "/opt/pydantic-${v%.*}" "pydantic==$v"; done
# If the setup command links a folder at /tmp/deps, its packages replace the installed ones.
RUN echo "import os, sys; os.path.isdir('/tmp/deps') and sys.path.insert(0, '/tmp/deps')" > /usr/local/lib/python3.12/site-packages/deps.pth
