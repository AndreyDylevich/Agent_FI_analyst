import json
from types import SimpleNamespace

import pytest

from agent.tools import extract_ifrs_rollforward_batch as batch


@pytest.mark.parametrize('content', [
    '[]', '{}', '[{"year":true,"topic":"debt"}]',
    '[{"year":2023,"topic":"debt","db":"main.db"}]',
    '[{"year":2023,"topic":"financing"}]',
    '[{"year":2099,"topic":"debt"}]',
    '[{"year":2023,"topic":"debt"},{"year":2023,"topic":"debt"}]',
    '[{"year":2023,"year":2024,"topic":"debt"}]',
])
def test_invalid_batch_cannot_start_paid_source_calls_or_create_outputs(content, tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Invalid batch started a subprocess')
    monkeypatch.setattr(batch.subprocess, 'run', forbidden)
    with pytest.raises(SystemExit) as error:
        batch.main(['--ticker', 'SGZH', '--cases', content, '--output', str(tmp_path / 'new')])
    assert error.value.code == 2 and not (tmp_path / 'new').exists()


def test_failed_source_keeps_its_artifacts_and_does_not_skip_other_cases(tmp_path, monkeypatch):
    calls = []
    codes = iter([1, 0, 0])
    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=next(codes))
    monkeypatch.setattr(batch.subprocess, 'run', run)
    output = tmp_path / 'new'
    cases = json.dumps([{'year': 2023, 'topic': 'debt'}, {'year': 2023, 'topic': 'leases'}])
    args = ['--ticker', 'SGZH', '--cases', cases, '--archive', str(tmp_path / 'source archive'), '--output', str(output)]
    assert batch.main(args) == 1
    report = json.loads((output / 'rollforward_batch_check.json').read_text())
    assert report['complete'] and [c['ok'] for c in report['cases']] == [False, True]
    assert report['cases'][0]['mapping_returncode'] is None
    assert len(calls) == 3 and calls[-1][2] == 'agent.tools.map_ifrs_rollforward'
    assert str(tmp_path / 'source archive') in calls[0]
    assert all('--db' not in command and '--reference-mode' not in command for command in calls)
    with pytest.raises(SystemExit):
        batch.main(args)
    assert len(calls) == 3
