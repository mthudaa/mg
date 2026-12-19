"""Configuration file loading stays inside the worktree and protects secrets."""
import pytest


@pytest.mark.parametrize('path', ['.env', '.env.json', 'private/.env.local',
                                  '../macro.json', '/tmp/macro.json'])
def test_macro_path_rejected_without_reading(monkeypatch, path):
    from mg.agent.handlers import layout
    calls=[]
    monkeypatch.setattr(layout,'load_obj',lambda *args:calls.append(args))
    with pytest.raises(ValueError):
        layout.load_macro_config(path)
    assert not calls


def test_macro_symlink_cannot_escape_root(monkeypatch,tmp_path):
    from mg.agent.handlers import layout
    root=tmp_path/'repo';root.mkdir()
    outside=tmp_path/'external.json';outside.write_text('{}')
    (root/'macro.json').symlink_to(outside)
    monkeypatch.setattr(layout,'repo_root',lambda:root)
    calls=[]
    monkeypatch.setattr(layout,'load_obj',lambda *args:calls.append(args))
    with pytest.raises(ValueError,match='worktree'):
        layout.load_macro_config('macro.json')
    assert not calls


def test_repository_json_and_inline_config_work(monkeypatch,tmp_path):
    from mg.agent.handlers import layout
    path=tmp_path/'macro.json';path.write_text('{"guardring":"ordinary"}')
    monkeypatch.setattr(layout,'repo_root',lambda:tmp_path)
    assert layout.load_macro_config('macro.json')=={'guardring':'ordinary'}
    assert layout.load_macro_config('{"enabled":false}')=={'enabled':False}


def test_json_alias_to_secret_is_rejected_before_read(monkeypatch,tmp_path):
    from mg.agent.handlers import layout
    (tmp_path/'macro.json').symlink_to(tmp_path/'.env.json')
    monkeypatch.setattr(layout,'repo_root',lambda:tmp_path)
    calls=[]
    monkeypatch.setattr(layout,'load_obj',lambda *args:calls.append(args))
    with pytest.raises(ValueError,match='secret'):
        layout.load_macro_config('macro.json')
    assert not calls
