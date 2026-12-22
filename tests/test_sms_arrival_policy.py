"""Regression checks for bounded, affirmative arrival phrases."""
import pytest

from app.services.sms.arrival_decision import is_positive_arrival_phrase, classify_arrival_phrase


@pytest.mark.parametrize('body', ["I'm here", "I've arrived", "I'm parked", "I am here", "I have arrived", "here", "Hey, I've arrived outside!", "I'm here, outside", "I'm here now, at the entrance"])
def test_affirmative_arrival_phrases(body):
    assert is_positive_arrival_phrase(body, ['here', 'arrived', 'outside', 'lobby'])


@pytest.mark.parametrize('body', ["I'm not there yet", 'where should I park?',
    "I will be here tomorrow", "I'm almost here", "I haven't arrived", ''])
def test_questions_negation_and_future_do_not_check_in(body):
    assert not is_positive_arrival_phrase(body, ['here', 'arrived', 'outside', 'lobby'])


@pytest.mark.parametrize('body', ["I'm here for my 6pm appointment", "I'm here to ask about another client", "I'm here tomorrow"])
def test_qualified_arrival_requests_clarification(body):
    assert classify_arrival_phrase(body, ['here', 'arrived', 'outside', 'lobby']) == 'clarification'
