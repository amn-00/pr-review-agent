"""A pytest plugin (`-p testproof.pytest_report`): writes each test's outcome as JSON.

JUnit XML isn't enough: its class names don't say which file a test is in. The file named by
TESTPROOF_REPORT gets {"exit": status, "tests": [[path from the repo root, "Class.test",
parameters, outcome]]}, one entry per test case, so a parametrized test has several.
"""

import json
import os
from pathlib import Path

ENV_VAR = "TESTPROOF_REPORT"


class Report:
    def __init__(self, config):
        self.root = Path(config.rootpath)
        self.repo = Path.cwd()
        self.outcomes: dict[str, str] = {}

    def pytest_collectreport(self, report):
        # A file that couldn't be imported, or was skipped as a whole: an entry with no test name.
        if not report.passed:
            self.outcomes[report.nodeid] = report.outcome

    def pytest_deselected(self, items):
        for item in items:
            self.outcomes[item.nodeid] = "skipped"

    def pytest_runtest_logreport(self, report):
        # Three reports per case (setup, call, teardown). A failure in any of them is a failure;
        # a skip or an expected failure means the case showed nothing.
        before = self.outcomes.get(report.nodeid)
        if report.failed:
            outcome = "failed"
        elif report.skipped or hasattr(report, "wasxfail"):
            outcome = "skipped"
        else:
            outcome = "passed"
        order = ("passed", "skipped", "failed")
        if before is None or order.index(outcome) > order.index(before):
            self.outcomes[report.nodeid] = outcome

    def pytest_sessionfinish(self, exitstatus):
        tests = []
        for nodeid, outcome in self.outcomes.items():
            file, _, name = nodeid.partition("::")
            path = os.path.relpath(self.root / file, self.repo).replace(os.sep, "/")
            name, _, params = name.partition("[")
            tests.append([path, name.replace("::", "."), params, outcome])
        data = {"exit": int(exitstatus), "tests": tests}
        Path(os.environ[ENV_VAR]).write_text(json.dumps(data), encoding="utf-8")


def pytest_configure(config):
    # With pytest-xdist the workers send their reports to the main process, which writes the file.
    if os.environ.get(ENV_VAR) and not hasattr(config, "workerinput"):
        config.pluginmanager.register(Report(config), "testproof-report")
