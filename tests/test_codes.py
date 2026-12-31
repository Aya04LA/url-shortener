import random

import pytest

from app.codes import ALPHABET, CODE_LENGTH, MAX_ID, CodeGenerator

gen = CodeGenerator(b"test-key")


def test_codes_are_seven_base62_characters():
    for i in (0, 1, 999, MAX_ID - 1):
        code = gen.encode(i)
        assert len(code) == CODE_LENGTH
        assert set(code) <= set(ALPHABET)


def test_encoding_is_reversible_so_codes_never_collide():
    rng = random.Random(42)
    sample = [0, 1, 2, MAX_ID - 1] + [rng.randrange(MAX_ID) for _ in range(2000)]
    for i in sample:
        assert gen.decode(gen.encode(i)) == i


def test_first_twenty_thousand_ids_get_distinct_codes():
    codes = {gen.encode(i) for i in range(20_000)}
    assert len(codes) == 20_000


def test_consecutive_ids_are_not_guessable():
    codes = [gen.encode(i) for i in range(1, 51)]
    assert codes != sorted(codes)
    # Neighbouring ids share almost no characters in the same positions.
    same = sum(a == b for x, y in zip(codes, codes[1:], strict=False) for a, b in zip(x, y, strict=False))
    assert same < len(codes) * CODE_LENGTH * 0.2


def test_reroll_gives_a_different_code_for_the_same_id():
    assert gen.encode(7, attempt=1) != gen.encode(7)
    assert gen.decode(gen.encode(7, attempt=1)) == 7


def test_codes_depend_on_the_secret_key():
    assert CodeGenerator(b"other").encode(123) != gen.encode(123)


@pytest.mark.parametrize("bad", [-1, MAX_ID])
def test_rejects_ids_out_of_range(bad):
    with pytest.raises(ValueError):
        gen.encode(bad)
