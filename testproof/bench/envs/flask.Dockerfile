FROM python:3.12-slim
RUN pip install -q werkzeug==3.1.3 jinja2==3.1.6 markupsafe==3.0.3 itsdangerous==2.2.0 click==8.1.8 blinker==1.9.0 asgiref==3.8.1 python-dotenv==1.1.1 cryptography==45.0.7 greenlet pytest==8.4.2
# The tests read flask's version, so its metadata stays, but its code comes from the tree.
# The .pth covers subprocesses that tests start without PYTHONPATH, and the examples' own tests.
RUN pip install -q --no-deps flask==3.1.2 && rm -r /usr/local/lib/python3.12/site-packages/flask && printf '/tmp/w/src\n/tmp/w/examples/tutorial\n/tmp/w/examples/javascript\n' > /usr/local/lib/python3.12/site-packages/tree.pth
