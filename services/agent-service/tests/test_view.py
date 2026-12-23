from types import SimpleNamespace
from uuid import uuid4

from main import _view


class FakeGraph:
    def __init__(self, messages):
        self._snapshot = SimpleNamespace(values={"messages": messages}, interrupts=())

    def get_state(self, config):
        return self._snapshot


def test_grower_sees_reply_without_nova_tags():
    text = "<thinking> I have the plan. </thinking> <response> No water is needed today. </response>"
    graph = FakeGraph([{"role": "assistant", "content": [{"text": text}]}])

    view = _view(graph, uuid4())

    assert [m.text for m in view.messages] == ["No water is needed today."]
