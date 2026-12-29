"""Small helpers several test files share."""

import time
from unittest.mock import Mock


def wait_for(mock, timeout=2.0):
    """Wait until `mock` has been called (by a background thread), up to `timeout` s."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if mock.called:
            return
        time.sleep(0.02)


def action_context(user_id="U1"):
    """A Bolt context for an action handler, as `user_id`."""
    context = Mock()
    context.user_id = user_id
    return context
