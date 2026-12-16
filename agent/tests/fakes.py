from muse.memory_store import MemoryRecord, OwnershipError, Turn

from conftest import ALICE, SID


class FakeMemory:
    def __init__(self, records=None, turns=None, retrieve_error=None):
        self.actor_id = ALICE
        self.session_id = SID
        self.records = list(records or [])
        self.turns = list(turns or [])
        self.retrieve_calls = []
        self.appended = []
        self.deleted = []
        self.retrieve_error = retrieve_error
        self.hidden = set()

    def append_turn(self, role, text):
        self.appended.append((role, text))
        self.turns.append(Turn(role, text, f"2026-12-01T00:{len(self.appended):02d}:00+00:00"))
        return f"ev-{len(self.appended)}"

    def recent_turns(self, n):
        return self.turns[-n:]

    def retrieve(self, query, top_k=10):
        self.retrieve_calls.append((query, top_k))
        if self.retrieve_error:
            raise self.retrieve_error
        return [r for r in self.records][:top_k]

    def list_records(self):
        return list(self.records)

    def delete_record(self, rid):
        if rid not in {r.id for r in self.records}:
            raise OwnershipError(rid)
        self.deleted.append(rid)
        self.records = [r for r in self.records if r.id != rid]

    def stage_instant(self, text, kind):
        self.staged = getattr(self, "staged", []) + [(kind, text)]
        return "inst-new"

    def remember(self, text, leaf="explicit"):
        self.remembered = getattr(self, "remembered", []) + [(leaf, text)]
        return "rid-new"

    def list_sessions(self):
        return []

    def hidden_ids(self):
        return self.hidden


class FakeProfiles:
    def __init__(self, profile=None, goals=None):
        self.profile = profile or {}
        self.goals = goals or []

    def get_profile(self):
        return dict(self.profile)

    def list_goals(self):
        return list(self.goals)


def R(rid, kind, text, score=0.8):
    leaf = {"fact": "facts", "preference": "preferences", "episode": "episodes", "explicit": "explicit"}[kind]
    return MemoryRecord(rid, kind, text, f"/u/{ALICE}/{leaf}", "2026-12-01T00:00:00+00:00", score)


def T(role, text):
    return Turn(role, text, "2026-12-01T00:00:00+00:00")
