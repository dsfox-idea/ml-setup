import os

from config import token_is_set

os.environ.pop('API_TOKEN', None)
assert token_is_set() is False
os.environ['API_TOKEN'] = 'x'
assert token_is_set() is True
os.environ['API_TOKEN'] = ''
assert token_is_set() is False
