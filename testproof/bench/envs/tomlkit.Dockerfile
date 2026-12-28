FROM python:3.12-slim
RUN pip install -q "pytest>=7.2,<9" "PyYAML>=6,<7"
# tests/toml-test is a git submodule, which isn't in the mounted tree. These are the two commits
# it has pointed to in the last 2 years: before and after TOML 1.1 support.
RUN python -c "import io, tarfile, urllib.request as u; [tarfile.open(fileobj=io.BytesIO(u.urlopen(f'https://codeload.github.com/BurntSushi/toml-test/tar.gz/{sha}').read())).extractall('/opt', filter='data') for sha in ('27837d38aa7cc9ff385ed1316a8fef68394395dd', '08ed8697864548b3cdb4b8decbf496bef47e1c82')]" \
 && mv /opt/toml-test-27837d38aa7cc9ff385ed1316a8fef68394395dd /opt/toml-test-1.0 \
 && mv /opt/toml-test-08ed8697864548b3cdb4b8decbf496bef47e1c82 /opt/toml-test-1.1
