"""The tiny JSON path dialect of API source configurations
(app/services/json_path.py): keys, quoted keys, indexes, wildcards, the
root -- and nothing more."""

import pytest

from app.services import json_path

DOC = {
    'success': True,
    'data': {
        'total': 2,
        'result': [
            {'id': 1, 'title': 'Eins', 'fragments': [{'content': '<p>a</p>', 'tags': ['x', 'y']}, {'content': '<p>b</p>', 'tags': ['y']}]},
            {'id': 'zwei', 'title': None, 'fragments': []},
        ],
        'sabio-auth-token': 'tok',
        "it's": 'quoted',
    },
}


@pytest.mark.parametrize('path, expected', [
    ('$', [DOC]),
    ('', [DOC]),
    ('success', [True]),
    ('data.total', [2]),
    ('$.data.total', [2]),
    ('data["sabio-auth-token"]', ['tok']),
    ("data['sabio-auth-token']", ['tok']),
    ('data["it\'s"]', ['quoted']),
    ("data['it\\'s']", ['quoted']),
    ('data.result[0].id', [1]),
    ('data.result[1].id', ['zwei']),
    ('data.result[5].id', []),
    ('data.result[*].id', [1, 'zwei']),
    ('data.result.*.id', [1, 'zwei']),
    # JSON null contributes nothing.
    ('data.result[*].title', ['Eins']),
    ('data.result[*].fragments[*].content', ['<p>a</p>', '<p>b</p>']),
    ('data.result[0].fragments[*].tags[*]', ['x', 'y', 'y']),
    ('data.missing.deeper', []),
    ('success.nope', []),
    ('$["data"].total', [2]),
])
def test_values(path, expected):
    assert json_path.values(DOC, path) == expected


def test_a_list_at_the_end_is_one_value_unless_flattened():
    assert json_path.values(DOC, 'data.result[0].fragments[0].tags') == [['x', 'y']]
    assert json_path.flat_values(DOC, 'data.result[0].fragments[0].tags') == ['x', 'y']
    assert [item['id'] for item in json_path.flat_values(DOC, 'data.result')] == [1, 'zwei']
    assert json_path.flat_values([1, None, 2], '$') == [1, 2]


def test_wildcard_over_an_object_yields_its_values():
    assert json_path.values({'a': {'x': 1, 'y': 2}}, 'a.*') == [1, 2]


def test_first():
    assert json_path.first(DOC, 'data.result[*].id') == 1
    assert json_path.first(DOC, 'data.nothing') is None
    assert json_path.first(DOC, 'data.result[1].title') is None
    assert json_path.first('scalar', '$') == 'scalar'


def test_dollar_prefixed_key_is_an_ordinary_key():
    assert json_path.values({'$ref': 'x'}, '$ref') == ['x']


@pytest.mark.parametrize('path', [
    'a..b', 'a.', '.a', 'a[', 'a[x]', 'a[-1]', 'a["x"', 'a["x"x]', 'a[*', 'a b', 'a]', '$.', 'a.b[0]c', 'x' * 257,
])
def test_invalid_paths_raise(path):
    with pytest.raises(ValueError):
        json_path.parse(path)


def test_has_wildcard():
    assert json_path.has_wildcard('a[*].b')
    assert json_path.has_wildcard('a.*')
    assert not json_path.has_wildcard('a[0].b')
    assert not json_path.has_wildcard('$')
