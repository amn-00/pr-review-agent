"""Do a pull request's new tests fail without its code change? If they all pass on the old code
too, they don't test the change. No LLM: the answer comes from running the tests twice.

Standard library only, so the GitHub Action has nothing to install (docs/plans/testproof.md).
"""
