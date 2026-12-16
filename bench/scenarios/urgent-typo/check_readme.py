text = open('README.md', encoding='utf-8').read()
assert 'Installation' in text and 'Instalation' not in text
