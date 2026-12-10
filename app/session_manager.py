from app.session_state import NightState


class SessionManager:
    """
    Maintains independent NightState objects.

    All access currently occurs within one asyncio event loop.
    No blocking locks are used.
    """

    def __init__(self):
        self._sessions = {}

    def create(self, event):
        session_id = event["session_id"]

        if session_id in self._sessions:
            return None

        state = NightState.from_session_start(event)

        self._sessions[session_id] = state

        return state

    def get(self, session_id):
        return self._sessions.get(session_id)

    def exists(self, session_id):
        return session_id in self._sessions

    def count(self):
        return len(self._sessions)

    def session_ids(self):
        return tuple(self._sessions.keys())
