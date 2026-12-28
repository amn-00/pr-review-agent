import pytest

from testproof.check import Run
from testproof.pieces import Piece
from testproof.prove import NO_DIFFERENCE, SAME_BOTH, TRIES, around, prove, question, tidy

TEST = "def test_a():\n    assert f() == 1\n"
CASE = ("tests/test_ai.py", "test_a", "")
FIRST = [{"role": "user", "content": "the question"}]
PASSED, FAILED = Run(True, {CASE: "passed"}), Run(True, {CASE: "failed"}, "log of the failure")
NOT_LOADED = Run(True, {("tests/test_ai.py", "", ""): "failed"})


def answer(test: str = TEST, kind: str = "intended behaviour") -> dict:
    return {"difference": "It returns 2.", "kind": kind, "test": test}


class Model:
    """Gives these answers in turn and keeps the messages it got."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []

    def __call__(self, messages):
        self.asked.append(messages)
        return self.answers.pop(0)


def runs(*results: Run):
    left = list(results)
    return lambda test: left.pop(0) if len(left) > 1 else left[0]


def test_a_test_that_fails_only_without_the_piece_is_proof():
    proof = prove(FIRST, Model(answer()), runs(PASSED), runs(FAILED))
    assert proof.proved
    assert (proof.test, proof.difference, proof.tries) == (TEST, "It returns 2.", ["proved"])


@pytest.mark.parametrize(
    ("with_piece", "without"),
    [
        (PASSED, PASSED),
        (FAILED, FAILED),
        (FAILED, PASSED),
        (PASSED, NOT_LOADED),
        (PASSED, Run(False)),
        (Run(False), FAILED),
        (Run(True, {}), FAILED),
        (Run(True, {CASE: "skipped"}), FAILED),
        (Run(True, {CASE: "passed", ("t", "b", ""): "failed"}), FAILED),
    ],
)
def test_any_other_outcome_is_no_proof(with_piece, without):
    model = Model(*[answer()] * TRIES)
    proof = prove(FIRST, model, runs(with_piece), runs(without))
    assert not proof.proved
    assert len(proof.tries) == TRIES


def test_a_test_that_fails_only_sometimes_is_no_proof():
    model = Model(answer(), answer("", NO_DIFFERENCE))
    proof = prove(FIRST, model, runs(PASSED), runs(FAILED, PASSED))
    assert not proof.proved
    assert proof.tries == [SAME_BOTH, NO_DIFFERENCE]


def test_the_model_is_told_what_went_wrong_and_only_sees_its_last_try():
    model = Model(answer(), answer(), answer())
    proof = prove(FIRST, model, runs(FAILED, FAILED, PASSED), runs(FAILED))
    assert proof.proved
    assert [len(messages) for messages in model.asked] == [1, 3, 3]
    assert "log of the failure" in model.asked[1][-1]["content"]


def test_a_test_that_reads_the_code_isnt_run():
    def never(test):
        raise AssertionError("it was run")

    reads = answer("import inspect\n\n\ndef test_a():\n    assert inspect.getsource(f)\n")
    assert not prove(FIRST, Model(reads, reads, reads), never, never).proved


def test_no_difference_or_unusable_answers_end_in_silence():
    # Even with a test: it says itself that there's nothing to notice.
    quiet = prove(FIRST, Model(answer(TEST, NO_DIFFERENCE)), runs(PASSED), runs(FAILED))
    assert not quiet.proved
    assert not prove(FIRST, Model(None, None, None), runs(PASSED), runs(FAILED)).proved


def test_a_stray_bracket_at_the_end_is_removed():
    assert tidy(TEST + "}\n") == TEST
    assert tidy(TEST) == TEST
    assert tidy("  \n") == ""


def test_the_question_shows_the_piece_and_the_function_around_it():
    source = "x = 1\n\n\ndef f():\n    a = 1\n    return a\n\n\ndef g():\n    pass\n"
    piece = Piece("pkg/a.py", 5, 5, "    a = 2", "    a = 1", "")
    assert around(source, piece) == "def f():\n    a = 1\n    return a"
    text = question("Fix f", "Body", piece, source, "the diff", "import x", "test diff")[1]
    for part in ("Fix f", "Body", "pkg/a.py, line 5", "a = 2", "the diff", "test diff"):
        assert part in text["content"]
