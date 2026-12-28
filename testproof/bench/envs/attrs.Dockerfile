FROM python:3.12-slim
RUN pip install -q cloudpickle==3.1.2 hypothesis pympler==1.1 pytest==9.0.2 pytest-xdist==3.8.0 pytest-codspeed==4.2.0
# The tests read attrs' metadata, so that stays, but its code comes from the tree.
# The .pth covers subprocesses that tests start without PYTHONPATH.
RUN pip install -q attrs==25.4.0 && rm -r /usr/local/lib/python3.12/site-packages/attr /usr/local/lib/python3.12/site-packages/attrs && echo /tmp/w/src > /usr/local/lib/python3.12/site-packages/tree.pth
