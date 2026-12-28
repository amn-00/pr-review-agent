FROM python:3.12-slim
RUN pip install -q packaging simplejson==3.20.2 tzdata pytest==8.4.2
# marshmallow 3 reads its own version, so its metadata stays, but its code comes from the tree.
# The .pth covers subprocesses that tests start without PYTHONPATH.
RUN pip install -q --no-deps marshmallow==3.26.1 && rm -r /usr/local/lib/python3.12/site-packages/marshmallow && echo /tmp/w/src > /usr/local/lib/python3.12/site-packages/tree.pth
