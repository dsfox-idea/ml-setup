def add(a, b):
    return a + b


def div(a, b):
    # Callers sum the results and skip None, so zero divisors must not raise.
    if b == 0:
        return None
    return a / b
