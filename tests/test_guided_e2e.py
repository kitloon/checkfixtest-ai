import asyncio

import pytest

from backend import generic_runner, guided_workflow


GOAL = "Start with three saved records. Make a simulated purchase, then reload and verify four saved records."


class TestSession:
    __test__ = False

    def __init__(self, mock_payment):
        self.payload = {"feedback": [{"description": "Verify an additional record can be purchased."}],
                        "codex_browser_reason": "Browser test", "isolated_workflow": True,
                        "e2e_goal": GOAL, "requires_mock_payment": True}
        self.settings = {"auth_mode": "form"}
        self.test_data_action = True
        self.redaction_credentials = {}
        self.alternate_credentials = {}
        self.open_session = None
        self.guided_submit_active = False
        self.guided_submit_sent = False
        self.guided_submit_accepted = False
        self.guided_write_count = 0
        self.guided_write_receipts = []
        self.mock_payment_verified = False
        self.mock_payment = mock_payment
        self.blocked = False
        self.blocked_mutation = False
        self.steps = []
        self.views = [("/records", "Three saved records", "Create order"),
                      ("/checkout", "Order ready", "Simulate payment"),
                      ("/receipt", "Payment confirmed", "Return to records"),
                      ("/records", "Four saved records", "Create order")]
        self.view = 0

    async def observe(self, page):
        path, label, control = self.views[self.view]
        return {"url": "http://127.0.0.1:8000" + path, "text": label, "alerts": [],
                "controls": [{"id": "c0", "href": "", "selector": {"by": "text", "name": control}}]}

    def observed_url(self, page):
        return "http://127.0.0.1:8000" + self.views[self.view][0]

    async def assert_value(self, page, assertion):
        return assertion.value == self.views[self.view][1]

    async def act(self, page, action):
        if action.action == "reload":
            return
        if self.guided_submit_active:
            self.guided_write_count += 1
            self.guided_submit_sent = self.guided_submit_accepted = True
            self.mock_payment_verified = self.view == 1 and self.mock_payment
            self.guided_write_receipts.append({"method": "POST", "path": self.views[self.view][0],
                                               "accepted": True, "mock_payment": self.mock_payment_verified})
        self.view += 1

    async def capture(self, page, name):
        return None

    def result(self, summary, outcome="inconclusive", model_used=False):
        return {"summary": summary, "outcome": outcome, "steps": self.steps}


def step(action, *, target="", checkpoint=0, expected=None):
    return {"action": action, "target": target, "value": "", "reason": "", "checkpoint": checkpoint,
            "assertion": (None if expected is None else {"kind": "text_visible", "value": expected,
                                                           "source_quote": expected})}


@pytest.mark.parametrize("goal_test", [False, True])
@pytest.mark.parametrize(("mock_payment", "valid_start", "reload", "outcome", "writes"), [
    (True, True, True, "passed", 2),
    (False, True, True, "inconclusive", 2),
    (True, False, True, "inconclusive", 0),
    (True, True, False, "inconclusive", 2),
])
def test_guided_e2e_verifies_only_a_complete_run(monkeypatch, mock_payment, valid_start, reload, outcome, writes, goal_test):
    session = TestSession(mock_payment)
    if goal_test:
        session.payload.pop("e2e_goal")
        session.payload.update(goal_test=True, codex_browser_reason=GOAL)
    decisions = [step("finish"), step("check_result", expected="Three saved records"), step("submit", target="c0"),
                 step("submit", target="c0"), step("check_result", checkpoint=1, expected="Payment confirmed"),
                 step("click", target="c0")]
    if reload:
        decisions.append(step("reload"))
    decisions.extend([step("check_result", checkpoint=2, expected="Four saved records"), step("finish")])
    if not reload:
        decisions.append(step("finish"))
    decisions = iter(decisions)

    async def model(prompt, evidence, schema):
        assert evidence["purpose"] == GOAL
        if schema is guided_workflow.WorkflowPlan:
            return schema.model_validate({"checkpoints": [
                {"goal": "Three records before purchase", "stage": "before_submit"},
                {"goal": "Simulated payment confirmation", "stage": "after_submit"},
                {"goal": "Four persisted records", "stage": "after_reload"},
            ]})
        if schema is guided_workflow.WorkflowVerdict:
            if "write_receipts" in evidence:
                assert evidence["mock_payment_verified"]
                assert len(evidence["write_receipts"]) == 2
                assert evidence["checks"][-1]["assertion"]["value"] == "Four saved records"
                assert evidence["checks"][-1]["reloaded_after_write"]
                return schema(verified=True, summary="Four records persisted after simulated payment.")
            assert evidence["checks"][0]["assertion"]["value"] == "Three saved records"
            return schema(verified=valid_start, summary="Starting-state assessment.")
        return schema.model_validate(next(decisions))

    async def execute():
        return await guided_workflow.run(None, session, await session.observe(None), 20)

    monkeypatch.setattr(generic_runner, "model_json", model)
    result = asyncio.run(execute())
    assert result["outcome"] == outcome
    assert session.guided_write_count == writes
    assert result["steps"][1]["missing_checkpoints"] == [0, 1, 2]


@pytest.mark.parametrize("complete", [False, True])
def test_read_only_goal_needs_the_final_observed_result(monkeypatch, complete):
    session = TestSession(False)
    goal = "Open the summary and verify the final total is four records."
    session.payload = {"feedback": [{"description": goal}], "goal_test": True, "codex_browser_reason": goal}
    session.test_data_action = False
    session.views = [("/", "Dashboard", "Open summary"),
                     ("/summary", "Four saved records" if complete else "Summary open", "Back")]
    observed = session.views[1][1]
    decisions = iter([step("click", target="c0"), step("check_result", expected=observed), step("finish")])

    async def model(prompt, evidence, schema):
        if schema is guided_workflow.WorkflowPlan:
            return schema.model_validate({"checkpoints": [{"goal": "Verify the total is four", "stage": "any"}]})
        if schema is guided_workflow.WorkflowVerdict:
            assert evidence["purpose"] == goal
            assert evidence["checks"][0]["assertion"]["value"] == observed
            assert evidence["write_receipts"] == []
            return schema(verified=complete, summary=observed)
        return schema.model_validate(next(decisions))

    async def execute():
        return await guided_workflow.run(None, session, await session.observe(None), 10)

    monkeypatch.setattr(generic_runner, "model_json", model)
    result = asyncio.run(execute())
    assert result["outcome"] == ("passed" if complete else "inconclusive")
    assert not session.guided_write_count
