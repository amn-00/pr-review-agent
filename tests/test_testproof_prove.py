import pytest

from testproof.check import Run
from testproof.pieces import Piece
from testproof.prove import (
    INTENDED,
    NO_DIFFERENCE,
    SAME_BOTH,
    around,
    example,
    helpers,
    prove,
    question,
    read_answer,
)

TEST = "def test_a():\n    assert f() == 1\n"
CASE = ("tests/test_ai.py", "test_a", "")
CONFTEST = "import pytest\n\n\n@pytest.fixture\ndef client():\n    return 1\n\n\ndef other(): ...\n"
FIRST = [{"role": "user", "content": "the question"}]
PASSED, FAILED = Run(True, {CASE: "passed"}), Run(True, {CASE: "failed"}, "log of the failure")
NOT_LOADED = Run(True, {("tests/test_ai.py", "", ""): "failed"})


def answer(test: str = TEST, kind: str = INTENDED) -> str:
    return f"KIND: {kind}\nDIFFERENCE: It returns 2.\n```python\n{test}```\n"


class Model:
    """Gives these answers in turn and keeps the messages it got."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []

    def __call__(self, messages):
        self.asked.append(messages)
        return self.answers.pop(0)


def try_all(model: Model, run_with, run_without):
    return prove(FIRST, [model] * len(model.answers), run_with, run_without)


def runs(*results: Run):
    left = list(results)
    return lambda test: left.pop(0) if len(left) > 1 else left[0]


def test_a_test_that_fails_only_without_the_piece_is_proof():
    proof = try_all(Model(answer()), runs(PASSED), runs(FAILED))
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
    model = Model(*[answer()] * 3)
    proof = try_all(model, runs(with_piece), runs(without))
    assert not proof.proved
    assert len(proof.tries) == 3


def test_a_test_that_fails_only_sometimes_is_no_proof():
    model = Model(answer(), answer("", NO_DIFFERENCE))
    proof = try_all(model, runs(PASSED), runs(FAILED, PASSED))
    assert not proof.proved
    assert proof.tries == [SAME_BOTH, NO_DIFFERENCE]


def test_the_model_is_told_what_went_wrong_and_only_sees_its_last_try():
    model = Model(answer(), answer(), answer())
    proof = try_all(model, runs(FAILED, FAILED, PASSED), runs(FAILED))
    assert proof.proved
    assert [len(messages) for messages in model.asked] == [1, 3, 3]
    assert "log of the failure" in model.asked[1][-1]["content"]


def test_a_test_that_reads_the_code_isnt_run():
    def never(test):
        raise AssertionError("it was run")

    reads = answer("import inspect\n\n\ndef test_a():\n    assert inspect.getsource(f)\n")
    assert not try_all(Model(reads, reads, reads), never, never).proved


def test_no_difference_or_unusable_answers_end_in_silence():
    # Even with a test: it says itself that there's nothing to notice.
    quiet = try_all(Model(answer(TEST, NO_DIFFERENCE)), runs(PASSED), runs(FAILED))
    assert not quiet.proved
    assert not try_all(
        Model("", "I think so", f"KIND: {INTENDED}"), runs(PASSED), runs(FAILED)
    ).proved


def test_a_test_that_isnt_python_is_sent_back_without_running_it():
    broken = answer('"""\n' + TEST)
    proof = try_all(Model(broken, answer()), runs(PASSED), runs(FAILED))
    assert proof.proved
    assert proof.tries[0].startswith("It isn't valid Python")


def test_the_tries_go_through_the_models_in_order():
    small, big = Model(answer(), answer()), Model(answer())
    proof = prove(FIRST, [small, small, big], runs(PASSED), runs(PASSED, PASSED, FAILED))
    assert proof.proved
    assert (len(small.asked), len(big.asked)) == (2, 1)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (answer(), (INTENDED, "It returns 2.", TEST)),
        (
            f'**KIND:** "Side effect"\nDIFFERENCE: a\nb\n```\n{TEST}```',
            ("side effect", "a\nb", TEST),
        ),
        (f"KIND: {NO_DIFFERENCE}\nDIFFERENCE: none", (NO_DIFFERENCE, "none", "")),
        (f"KIND: {INTENDED}\nDIFFERENCE: a", None),
        ("KIND: unsure", None),
        ("", None),
    ],
)
def test_reading_an_answer(text, expected):
    assert read_answer(text) == expected


def test_odd_characters_and_a_block_around_the_whole_answer_are_handled():
    odd = answer("def\u202ftest_a():\n    assert\u00a0f() == 1\n")
    assert read_answer(odd) == (INTENDED, "It returns 2.", TEST)
    assert read_answer(f"```python\n{answer()}```") == (INTENDED, "It returns 2.", TEST)


def test_only_fixtures_are_listed():
    assert helpers([CONFTEST]) == "@pytest.fixture\ndef client()"


def test_the_example_is_async_if_the_code_is():
    plain = "def test_a():\n" + "    x = 1\n" * 8
    coroutine = "@pytest.mark.anyio\nasync def test_b():\n" + "    x = 1\n" * 9
    source = f"{plain}\n\n{coroutine}"
    assert example(source, "return 1") == plain.strip()
    assert example(source, "await f()") == coroutine.strip()
    assert example("x = 1\n", "") == ""


def test_the_question_shows_the_piece_and_the_function_around_it():
    source = "x = 1\n\n\ndef f():\n    a = 1\n    return a\n\n\ndef g():\n    pass\n"
    piece = Piece("pkg/a.py", 5, 5, "    a = 2", "    a = 1", "")
    assert around(source, piece) == "def f():\n    a = 1\n    return a"
    text = question("Fix f", "Body", piece, source, "the diff", TEST, "test diff", [CONFTEST])[1]
    for part in (
        "Fix f",
        "Body",
        "pkg/a.py, line 5",
        "a = 2",
        "the diff",
        TEST.strip(),
        "test diff",
        "def client()",
    ):
        assert part in text["content"]
