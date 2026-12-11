import json
from straightest.core import scan

scan()

config = {"host": "localhost", "port": 8080}
assert config["port"] >= 1024
assert config == {"host": "mistake", "port": 8080}