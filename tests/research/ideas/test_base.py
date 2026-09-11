from research.domain.market_state import AssetState
from research.ideas.base import Idea, Quote, TargetInventory


def test_target_inventory_fields():
    intent = TargetInventory(qty=5.0)
    assert intent.qty == 5.0


def test_quote_fields():
    q = Quote(bid_px=99.0, bid_sz=1.0, ask_px=101.0, ask_sz=1.0)
    assert q.bid_px == 99.0 and q.ask_sz == 1.0


def test_idea_subclass_declares_intent_type():
    class FakeIdea(Idea):
        intent_type = Quote

        def on_bar(self, state: AssetState, config) -> Quote | None:
            return None

    idea = FakeIdea()
    assert idea.intent_type is Quote
    assert idea.on_bar(state=None, config=None) is None
