import json
from types import SimpleNamespace

import pytest

from agent.tools import extract_ifrs_rollforward_batch as batch


@pytest.mark.parametrize('content', [
    '[]', '{}', '[{"year":true,"topic":"debt"}]',
    '[{"year":2023,"topic":"debt","db":"main.db"}]',
    '[{"year":2023,"topic":"unknown"}]',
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


def test_source_preflight_failure_blocks_all_paid_calls(tmp_path, monkeypatch):
    checked = []
    def verify(archive, ticker, cases):
        checked.extend((c['year'], c['topic']) for c in cases)
        raise ValueError('Last saved source is invalid')
    monkeypatch.setattr(batch, 'verified_saved_sources', verify)
    monkeypatch.setattr(batch.subprocess, 'run', lambda *a, **k: pytest.fail('Paid call before all sources verified'))
    output = tmp_path / 'new'
    cases = json.dumps([{'year': 2023, 'topic': 'debt'}, {'year': 2024, 'topic': 'debt'}])
    with pytest.raises(SystemExit) as error:
        batch.main(['--ticker', 'SGZH', '--cases', cases, '--inventory-archive', str(tmp_path),
                    '--mapping-passes', '2', '--output', str(output)])
    assert error.value.code == 2 and checked == [(2023, 'debt'), (2024, 'debt')] and not output.exists()


def test_two_fresh_mapping_passes_never_repeat_source_extraction(tmp_path, monkeypatch):
    saved = tmp_path / 'immutable source'
    monkeypatch.setattr(batch, 'verified_saved_sources', lambda *a: {(2023, 'debt'): saved})
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(batch.subprocess, 'run', run)
    output = tmp_path / 'new'
    assert batch.main(['--ticker', 'SGZH', '--cases', '[{"year":2023,"topic":"debt"}]',
                       '--inventory-archive', str(tmp_path), '--mapping-passes', '2',
                       '--output', str(output)]) == 0
    report = json.loads((output / 'rollforward_batch_check.json').read_text())
    assert report['complete'] and report['ok'] and report['source_model_calls'] == 0
    assert len(calls) == 2 and all(c[2] == 'agent.tools.map_ifrs_rollforward' for c in calls)
    assert all('--reuse-from' not in c and '--cached-only' not in c and '--db' not in c for c in calls)
    assert {c[c.index('--output') + 1] for c in calls} == {
        str(output / '2023/debt/rollforward_mapping'), str(output / '2023/debt/rollforward_mapping_pass2')}
    assert all(str(saved / 'inventory') in c for c in calls)


@pytest.mark.parametrize('extra,cases', [
    (['--mapping-passes', '2'], [{'year': 2023, 'topic': 'debt'}]),
    (['--inventory-archive', 'one', '--archive', 'two'], [{'year': 2023, 'topic': 'debt'}]),
    (['--inventory-archive', 'one', '--mapping-passes', '3'],
     [{'year': y, 'topic': t} for y in (2023, 2024, 2025) for t in ('debt', 'leases')]),
])
def test_mapping_replay_budget_and_ambiguous_source_fail_before_any_calls(extra, cases, tmp_path, monkeypatch):
    monkeypatch.setattr(batch, 'verified_saved_sources', lambda *a: pytest.fail('Invalid replay reached source reading'))
    monkeypatch.setattr(batch.subprocess, 'run', lambda *a, **k: pytest.fail('Invalid replay started paid call'))
    output = tmp_path / 'new'
    with pytest.raises(SystemExit) as error:
        batch.main(['--ticker', 'SGZH', '--cases', json.dumps(cases), '--output', str(output), *extra])
    assert error.value.code == 2 and not output.exists()


def test_native_financing_cases_use_general_pipeline_without_ocr(tmp_path,monkeypatch):
 calls=[]
 monkeypatch.setattr(batch.subprocess,'run',lambda cmd,**kw:(calls.append(cmd) or SimpleNamespace(returncode=0)))
 assert batch.main(['--ticker','MVID','--cases','[{"year":2023,"topic":"financing"},{"year":2024,"topic":"financing"}]','--output',str(tmp_path/'new')])==0
 assert len(calls)==4
 assert all(cmd[cmd.index('--topic')+1]=='financing' and '--ocr-archive' not in cmd for cmd in calls)


def test_explicit_atomic_mapping_version_is_forwarded_without_reinterpreting_sources(tmp_path,monkeypatch):
 calls=[]
 monkeypatch.setattr(batch.subprocess,'run',lambda cmd,**kw:(calls.append(cmd) or SimpleNamespace(returncode=0)))
 assert batch.main(['--ticker','MVID','--cases','[{"year":2024,"topic":"financing"}]','--mapping-version','7','--output',str(tmp_path/'new')])==0
 assert '--mapping-version' not in calls[0] and calls[1][calls[1].index('--mapping-version')+1]=='7'
 with pytest.raises(SystemExit):batch.main(['--ticker','MVID','--cases','[{"year":2024,"topic":"financing"}]','--mapping-version','9','--output',str(tmp_path/'bad')])
 assert len(calls)==2


def test_multiline_mode_is_explicit_and_cannot_start_paid_legacy_source(tmp_path,monkeypatch):
 calls=[]
 monkeypatch.setattr(batch.subprocess,'run',lambda cmd,**kw:(calls.append(cmd) or SimpleNamespace(returncode=0)))
 cases='[{"year":2024,"topic":"financing"}]'
 with pytest.raises(SystemExit):batch.main(['--ticker','MTSS','--cases',cases,'--mapping-version','8','--output',str(tmp_path/'bad')])
 assert not calls
 assert batch.main(['--ticker','MTSS','--cases',cases,'--inventory-version','8','--mapping-version','8','--output',str(tmp_path/'new')])==0
 assert calls[0][calls[0].index('--inventory-version')+1]=='8' and calls[1][calls[1].index('--mapping-version')+1]=='8'


def test_multiline_two_fresh_classifiers_reuse_one_new_source_inventory(tmp_path,monkeypatch):
 calls=[]
 monkeypatch.setattr(batch.subprocess,'run',lambda cmd,**kw:(calls.append(cmd) or SimpleNamespace(returncode=0)))
 assert batch.main(['--ticker','MTSS','--cases','[{"year":2024,"topic":"financing"}]','--inventory-version','8','--mapping-version','8','--mapping-passes','2','--output',str(tmp_path/'new')])==0
 assert [c[2] for c in calls]==['agent.tools.check_ifrs_rollforward','agent.tools.map_ifrs_rollforward','agent.tools.map_ifrs_rollforward']
 assert calls[1][calls[1].index('--inventory')+1]==calls[2][calls[2].index('--inventory')+1]
 assert calls[1][calls[1].index('--output')+1]!=calls[2][calls[2].index('--output')+1]
