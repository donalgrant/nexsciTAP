"""The store keeper (deploy/panel/functions/keeper.py):  the TAP task asks it to write the door's store, and may not write it itself."""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy" / "ec2"))
sys.path.insert(0, str(ROOT / "deploy" / "panel" / "functions"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from TAP import account  # noqa: E402
from test_account import CLIENT, GOOD, POOL, Cognito, jwt  # noqa: E402
from test_register_address import Store  # noqa: E402

import register_address  # noqa: E402

# Packaged, the keeper finds these two beside it (deploy/panel/deploy.sh copies them in).
sys.modules.setdefault('account', account)
sys.modules.setdefault('access_token', account.tool())
import keeper  # noqa: E402


@pytest.fixture(autouse=True)
def pool(monkeypatch):
    monkeypatch.setenv('ACCOUNT_POOL', POOL)
    monkeypatch.setenv('ACCOUNT_CLIENT', CLIENT)


def test_the_page_is_answered_for_the_person_cognito_names_and_no_other():
    s, c = Store(), Cognito()
    out = account.keep(jwt(**GOOD), {'action': 'make', 'name': 'laptop', 'days': 3}, s, 'arn', c)
    assert out['status'] == 200 and out['user'] == 'alice@example.edu' and out['body']['token'].startswith('aiab_')
    assert out['note'] == {'act': 'make', 'id': out['body']['id']} and out['cookie'] is None
    kept = [json.loads(v) for k, v in s.items.items() if k.startswith('t-')]
    assert [k['user'] for k in kept] == ['alice@example.edu']
    # A sign-in Cognito does not vouch for, or one of another pool, writes nothing.
    for bad in (account.keep(jwt(**GOOD), {'action': 'make', 'name': 'x'}, s, 'arn', Cognito(fails=True)),
                account.keep(jwt(**dict(GOOD, client_id='other')), {'action': 'make', 'name': 'x'}, s, 'arn', c)):
        assert bad['status'] == 401 and bad['user'] == ''
    assert len([k for k in s.items if k.startswith('t-')]) == 1


def test_a_session_comes_back_only_as_a_cookie():
    s = Store()
    out = account.keep(jwt(**GOOD), {'action': 'session'}, s, 'arn', Cognito())
    assert out['status'] == 200 and 'aiabs_' not in json.dumps(out['body'])
    assert out['cookie'].startswith(account.SESSION_COOKIE + '=aiabs_') and 'HttpOnly' in out['cookie']
    ended = account.keep(jwt(**GOOD), {'action': 'endsession', 'id': out['body']['session']}, s, 'arn', Cognito())
    assert ended['body'] == {'ended': True} and 'Max-Age=0' in ended['cookie']
    assert not [k for k in s.items if k.startswith('s-')]


class Lambda:
    def __init__(self, answer, error=False):
        self.answer, self.error, self.asked = answer, error, []

    def invoke(self, FunctionName, Payload):
        self.asked.append((FunctionName, json.loads(Payload)))
        out = {'Payload': io.BytesIO(json.dumps(self.answer).encode())}
        if self.error:
            out['FunctionError'] = 'Unhandled'
        return out


def test_the_task_hands_the_page_to_the_keeper_and_takes_its_answer():
    lam = Lambda({'status': 200, 'body': {'tokens': []}, 'user': 'a@b.edu', 'mfa': False, 'note': {}, 'cookie': None})
    out = account.through_keeper('keeper-fn', 'TOKEN', {'action': 'list'}, lam)
    assert out['status'] == 200 and lam.asked == [('keeper-fn', {'do': 'account', 'token': 'TOKEN', 'asked': {'action': 'list'}})]
    with pytest.raises(RuntimeError):
        account.through_keeper('keeper-fn', 'TOKEN', {}, Lambda({'errorMessage': 'boom'}, error=True))


def test_the_task_asks_the_keeper_for_addresses_and_names_none_itself():
    lam = Lambda({'written': ['3.4.5.6'], 'removed': []})
    assert register_address.through_keeper(lam, 'keeper-fn') == (['3.4.5.6'], [])
    assert lam.asked == [('keeper-fn', {'do': 'address'})]
    with pytest.raises(RuntimeError):
        register_address.through_keeper(Lambda({'errorMessage': 'x'}, error=True), 'keeper-fn')


class Cfn:
    def describe_stack_resource(self, StackName, LogicalResourceId):
        name = {'Cluster': 'the-cluster', 'Service': 'arn:aws:ecs:r:a:service/the-cluster/the-service'}[LogicalResourceId]
        return {'StackResourceDetail': {'PhysicalResourceId': name}}


class Ecs:
    def list_tasks(self, cluster, serviceName, desiredStatus):
        assert (cluster, serviceName, desiredStatus) == ('the-cluster', 'the-service', 'RUNNING')
        return {'taskArns': ['t1', 't2']}

    def describe_tasks(self, cluster, tasks):
        return {'tasks': [{'attachments': [{'type': 'ElasticNetworkInterface',
                                            'details': [{'name': 'networkInterfaceId', 'value': f'eni-{t}'}]}]}
                          for t in tasks]}


class Ec2:
    def describe_network_interfaces(self, NetworkInterfaceIds):
        return {'NetworkInterfaces': [{'Association': {'PublicIp': '3.4.5.6'}}, {'Association': {}}]}


def test_the_addresses_written_are_the_running_tasks_from_ecs():
    assert keeper.running_addresses(Cfn(), Ecs(), Ec2()) == ['3.4.5.6']


def test_addresses_are_written_and_stale_ones_go_and_tokens_stay():
    s = Store({'1-2-3-4': '1000', '9-9-9-9': '99000', 't-abc': '{}', 's-def': '{}'})
    gone = keeper.write_addresses(s, 'arn', ['3.4.5.6'], now=100000)
    assert gone == ['1-2-3-4']
    assert s.items == {'3-4-5-6': '100000', '9-9-9-9': '99000', 't-abc': '{}', 's-def': '{}'}


def test_the_keeper_does_only_its_two_things(monkeypatch):
    monkeypatch.setattr(keeper, 'TOKEN_STORE', 'arn')
    with pytest.raises(ValueError):
        keeper.handler({'do': 'put', 'key': 't-x', 'value': '{}'})


def test_with_a_keeper_the_task_may_not_write_the_store():
    stack = (ROOT / 'deploy' / 'fargate' / 'stack.yaml').read_text()
    role = stack[stack.index('  TaskRole:'):stack.index('  LoadBalancerSecurityGroup:')]
    branch = role[role.index('- HaveKeeper'):]
    keep, otherwise = branch.split('- Effect: Allow', 2)[1:]
    assert 'lambda:InvokeFunction' in keep and 'cloudfront-keyvaluestore' not in keep
    assert 'UpdateKeys' in otherwise
    assert 'STORE_KEEPER' in stack and 'register_address.py --keeper' in (ROOT / 'deploy' / 'ec2' / 'tap-entrypoint.sh').read_text()


def test_the_keeper_redeems_a_code_for_the_service_host(monkeypatch):
    from test_account import Keyed
    s = Keyed()
    monkeypatch.setattr(keeper, 'TOKEN_STORE', 'arn')
    monkeypatch.setattr(keeper, 'kvs', lambda: s)
    code = account.start_handoff(s, 'arn', 'alice@example.edu')
    out = keeper.handler({'do': 'redeem', 'code': code})
    assert out['status'] == 200 and out['cookie'].startswith('__Host-aiab_session=')
    assert keeper.handler({'do': 'redeem', 'code': code})['status'] == 403
