from straightest.core import scan

def sample(x):
    total = 0
    for i in range(x):
        total += i
    return total

def broken(x):
    a = x + 1
    b = a / 0
    c = b * 2
    return c

def test():
    assert sample(5) == 10
    assert {"zesd": 1, "test": 2} == {"zesd": 1, "test": 3}


result = scan(test)