FROM python:3.12-slim
RUN apt-get update -q && apt-get install -qy --no-install-recommends less
RUN pip install -q pytest==8.4.2 typing_extensions
# The tests read click's version, so its metadata stays, but its code comes from the tree.
# The .pth covers subprocesses that tests start without PYTHONPATH.
RUN pip install -q click==8.1.8 && rm -r /usr/local/lib/python3.12/site-packages/click && echo /tmp/w/src > /usr/local/lib/python3.12/site-packages/tree.pth
