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
    assert sample(5) == 6

sample(5)
result = scan(test)
print(result)