import asyncio
from types import SimpleNamespace

from backend import generic_runner, local_mock_workflow as mock


def test_mock_workflow_uses_exact_loopback_app_and_healthy_mock_backend(monkeypatch):
    monkeypatch.setenv('QA_LOCAL_MOCK_WORKFLOW_ORIGIN', 'http://127.0.0.1:5173')
    monkeypatch.setenv('QA_LOCAL_MOCK_WORKFLOW_API', 'http://127.0.0.1:8089')
    monkeypatch.setattr(mock, '_mock_listener', lambda api: api.endswith(':8089'))
    monkeypatch.setattr(mock, '_health', lambda url: True)
    assert mock.configuration('http://127.0.0.1:5173/membership') == 'http://127.0.0.1:8089'
    assert not mock.configuration('http://127.0.0.1:5174/')
    monkeypatch.setattr(mock, '_mock_listener', lambda api: False)
    assert not mock.configuration('http://127.0.0.1:5173/')


def test_mock_payment_is_bound_to_the_new_membership_order():
    app = 'http://127.0.0.1:5173'
    agent = generic_runner.AgentBrowser({
        'target_url': app,
        'browser_settings': {'target_url': app, 'allow_writes': True, 'isolated_test_origin': app},
        'follow_public_links': True, 'codex_browser_reason': 'Complete a local purchase',
        'guided_browser': True, 'test_data_action': True, 'isolated_workflow': True,
    })

    def request(path, data):
        return SimpleNamespace(method='POST', url=app + path, post_data_json=data)

    purchase = request(mock.MEMBERSHIP_CHECKOUT, {'membership': {'membershipId': '42'}})
    payment = request(mock.MOCK_PAYMENT, {'orderId': '123'})
    assert not agent.authorize_workflow_write(purchase)
    agent.guided_submit_active = True
    assert agent.authorize_workflow_write(purchase)
    assert not agent.authorize_workflow_write(request(mock.MEMBERSHIP_CHECKOUT, {'insurance': {}}))
    assert not agent.authorize_workflow_write(payment)

    class Reply:
        status = 200

        def __init__(self, data):
            self.data = data

        async def json(self):
            return {'success': True, 'data': self.data}

    agent.guided_write_receipts.append({'path': mock.MEMBERSHIP_CHECKOUT})
    asyncio.run(agent.record_workflow_write(mock.MEMBERSHIP_CHECKOUT, Reply({'orderGroupId': '123'})))
    assert agent.authorize_workflow_write(payment)
    assert not agent.authorize_workflow_write(request(mock.MOCK_PAYMENT, {'orderId': '999'}))
    assert not agent.authorize_workflow_write(purchase)
    agent.guided_write_receipts.append({'path': mock.MOCK_PAYMENT})
    asyncio.run(agent.record_workflow_write(mock.MOCK_PAYMENT, Reply({'orderId': '123'})))
    assert not agent.mock_payment_verified
    asyncio.run(agent.record_workflow_write(mock.MOCK_PAYMENT, Reply({'orderId': '123', 'mock_mode': 'true'})))
    assert agent.mock_payment_verified and not agent.authorize_workflow_write(payment)
