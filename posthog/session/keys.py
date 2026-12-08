import hashlib

# Django makes cookie keys of this length (`SessionBase._get_new_session_key`).
COOKIE_KEY_LENGTH = 32
# The `session_key` column is varchar(40). 40 hex characters keep 160 bits of the digest, which is
# more than a search for the cookie key behind a stored value can cover.
STORED_KEY_LENGTH = 40


def hashed_session_key(cookie_key: str) -> str:
    """The value the `session_key` column holds for a session whose cookie carries `cookie_key`.

    The cookie key is random and long, so a plain SHA-256 is enough. A salt or a slow hash protects
    values that an attacker can guess, and this value cannot be guessed.
    """
    return hashlib.sha256(cookie_key.encode()).hexdigest()[:STORED_KEY_LENGTH]


def stored_key_candidates(cookie_key: str) -> list[str]:
    """Every `session_key` column value that a cookie with `cookie_key` may read.

    A row written before keys were hashed holds the cookie key itself, so the cookie key is a
    candidate too. Only a value with the length of a cookie key gets that second candidate. A stored
    digest has a different length, so it is never looked up as it is.
    """
    candidates = [hashed_session_key(cookie_key)]
    if len(cookie_key) == COOKIE_KEY_LENGTH:
        candidates.append(cookie_key)
    return candidates


def is_hashed_stored_key(stored_key: str) -> bool:
    return len(stored_key) == STORED_KEY_LENGTH
