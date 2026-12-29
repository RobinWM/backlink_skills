from pathlib import Path
import sys

import pytest


SCRIPT_DIR = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPT_DIR))

from submission_profile import (  # noqa: E402
    SubmissionProfileError,
    founder_name_fields,
    split_founder_name,
)


def test_split_founder_name_keeps_remaining_tokens_in_last_name():
    assert split_founder_name('Brennan Lee Wong') == ('Brennan', 'Lee Wong')
    assert founder_name_fields('Ada Lovelace') == {
        'firstName': 'Ada',
        'lastName': 'Lovelace',
    }


@pytest.mark.parametrize('value', ['', 'Brennan', '   '])
def test_split_founder_name_rejects_single_token_or_missing_name(value):
    with pytest.raises(SubmissionProfileError, match='First Name and Last Name'):
        split_founder_name(value)
