"""Short codes: a database id, scrambled, then base62-encoded.

Sequential ids are unique by construction, so there are no collision checks
and no retries. But they're guessable: anyone could walk /1, /2, /3 and read
every link ever created. A keyed Feistel network fixes that by mapping ids into
a pseudo-random order. Because it's a permutation (one-to-one), uniqueness is
preserved, so we keep the "no collisions" property for free.

Numbers:
  - Output domain is [0, 2**41): about 2.2 trillion codes, and 2**41 < 62**7,
    so every code fits in 7 base62 characters.
  - The Feistel network works on 42 bits (two 21-bit halves). Outputs that land
    in the top half are fed back through ("cycle walking") until they fall
    inside the domain. That keeps it a permutation of exactly [0, 2**41).
  - Real ids use [0, 2**40). The upper half is reserved for re-rolling the rare
    generated code that collides with a custom alias someone already chose.
"""

import hashlib
import hmac

ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
CODE_LENGTH = 7
HALF_BITS = 21
HALF_MASK = (1 << HALF_BITS) - 1
DOMAIN = 1 << 41
MAX_ID = 1 << 40
ROUNDS = 4


def base62(n: int, width: int = CODE_LENGTH) -> str:
    chars = []
    while n:
        n, r = divmod(n, 62)
        chars.append(ALPHABET[r])
    return "".join(reversed(chars)).rjust(width, ALPHABET[0])


def unbase62(s: str) -> int:
    n = 0
    for ch in s:
        n = n * 62 + ALPHABET.index(ch)
    return n


class CodeGenerator:
    def __init__(self, key: bytes) -> None:
        self._key = key

    def _round(self, i: int, half: int) -> int:
        digest = hmac.new(self._key, bytes([i]) + half.to_bytes(3, "big"), hashlib.sha256).digest()
        return int.from_bytes(digest[:3], "big") & HALF_MASK

    def _feistel(self, x: int) -> int:
        left, right = x >> HALF_BITS, x & HALF_MASK
        for i in range(ROUNDS):
            left, right = right, left ^ self._round(i, right)
        return (left << HALF_BITS) | right

    def _feistel_inverse(self, x: int) -> int:
        left, right = x >> HALF_BITS, x & HALF_MASK
        for i in reversed(range(ROUNDS)):
            left, right = right ^ self._round(i, left), left
        return (left << HALF_BITS) | right

    def permute(self, x: int) -> int:
        x = self._feistel(x)
        while x >= DOMAIN:  # cycle walking: on average 2 passes
            x = self._feistel(x)
        return x

    def unpermute(self, y: int) -> int:
        y = self._feistel_inverse(y)
        while y >= DOMAIN:
            y = self._feistel_inverse(y)
        return y

    def encode(self, link_id: int, attempt: int = 0) -> str:
        """Code for `link_id`. attempt=1 gives a second code from the reserved range."""
        if not 0 <= link_id < MAX_ID:
            raise ValueError("link id out of range")
        if attempt not in (0, 1):
            raise ValueError("attempt must be 0 or 1")
        return base62(self.permute(link_id + attempt * MAX_ID))

    def decode(self, code: str) -> int:
        """Inverse of encode (attempt 0 or 1). Used by tests to prove it's one-to-one."""
        return self.unpermute(unbase62(code)) % MAX_ID
