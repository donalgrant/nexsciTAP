"""
Permissions wider than they need be, as GitHub Copilot's second round of reviews found them in the two
stack templates (donalgrant/nexsciTAP#12 and #22), narrowed on the night of 14 December 2026.  What a
template says is read here;  that AWS acts on it was tried on the live stacks (PROJECT-NOTES.md).
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PANEL = (ROOT / 'deploy' / 'panel' / 'stack.yaml').read_text()
SERVICE = (ROOT / 'deploy' / 'fargate' / 'stack.yaml').read_text()


def _block(text, start, lines=14):
    at = text.index(start)
    return '\n'.join(text[at:].splitlines()[:lines])


def test_only_this_accounts_alarms_may_write_to_the_administrator():
    policy = _block(PANEL, '  AlertTopicPolicy:', 18)
    assert "'aws:SourceAccount': !Ref AWS::AccountId" in policy and 'aws:SourceArn' in policy


def test_the_panel_deregisters_only_the_services_task_definitions():
    old = _block(PANEL, '- Sid: LimitsOldTaskDefinition', 4)
    assert 'ecs:DeregisterTaskDefinition' in old and 'task-definition/${ServiceStack}:*' in old
    assert not re.search(r"DeregisterTaskDefinition\]?\s*\n\s*Resource: '\*'", PANEL)


def test_the_keeper_describes_only_the_services_tasks():
    assert re.search(r"Action: ecs:DescribeTasks\s*\n\s*Resource: !Sub arn:aws:ecs:\$\{AWS::Region\}:\$\{AWS::AccountId\}:task/\$\{ServiceStack\}/\*", PANEL)
    assert 'Action: [ecs:ListTasks, ecs:DescribeTasks, ec2:DescribeNetworkInterfaces]' not in PANEL


def test_the_conversion_task_reaches_web_ports_and_nothing_else():
    group = _block(PANEL, '  IngestSecurityGroup:', 12)
    assert 'SecurityGroupEgress:' in group and group.count('IpProtocol: tcp') == 2 and 'FromPort: 443' in group and 'FromPort: 80' in group


def test_the_review_calls_its_one_model_and_through_its_profile():
    role = _block(PANEL, "Action: bedrock:InvokeModel\n                Resource: arn:aws:bedrock:*::foundation-model", 6)
    assert "'bedrock:InferenceProfileArn'" in role and 'inference-profile/${ReviewModel}' in role


def test_the_load_balancers_secret_can_hold_no_wildcard():
    for name in ('OriginSecret', 'OriginSecretPrevious'):
        block = _block(SERVICE, f'  {name}:\n', 10)
        pattern = re.search(r"AllowedPattern: '([^']+)'", block).group(1)
        for bad in ('*', '?' * 30, 'a' * 19 + '*', 'short'):
            assert not re.fullmatch(pattern, bad), (name, bad)
        assert re.fullmatch(pattern, 'A1b2_c3-' * 4)
    assert re.fullmatch(re.search(r"AllowedPattern: '([^']+)'", _block(SERVICE, '  OriginSecretPrevious:\n', 10)).group(1), '')


def test_outside_access_needs_the_keepers_own_address():
    rules = _block(SERVICE, 'Rules:', 20)
    assert "Assert: !Not [!Equals [!Ref KeeperUrl, '']]" in rules


def test_the_work_area_takes_no_unnamed_client():
    fs = _block(SERVICE, '  WorkFileSystem:', 22)
    assert 'FileSystemPolicy:' in fs and "'aws:SecureTransport': 'false'" in fs and 'Effect: Deny' in fs
    assert "'elasticfilesystem:AccessPointArn': !GetAtt WorkAccessPoint.Arn" in SERVICE      # and the task's role, by its access point
