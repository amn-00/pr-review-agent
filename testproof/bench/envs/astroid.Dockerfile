FROM python:3.12-slim
RUN pip install -q pytest==8.4.2 pytest-xdist==3.8.0 attrs==26.1.0 python-dateutil PyQt6==6.12.2 regex "setuptools<82" six "urllib3>1,<2" "typing_extensions>=4.16" mypy==2.5.0
