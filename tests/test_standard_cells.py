"""The 3.3 V standard-cell dependency is pinned and isolated from native PDKs."""
import io,tarfile
import pytest


def test_changed_archive_rejected_before_output(tmp_path):
    from mg.standard_cells import prepare_avalon
    source=tmp_path/'bad.tar.gz';source.write_bytes(b'changed upstream')
    with pytest.raises(ValueError,match='archive hash'):
        prepare_avalon(source,root=tmp_path,outdir=tmp_path/'out')
    assert not (tmp_path/'out').exists()


def test_archive_cannot_escape_or_install_links(tmp_path):
    from mg.standard_cells import _safe_members
    for name,link in [('provider/pdk/../../escape',False),('provider/pdk/link',True)]:
        buffer=io.BytesIO()
        with tarfile.open(fileobj=buffer,mode='w') as archive:
            m=tarfile.TarInfo(name)
            if link:m.type=tarfile.SYMTYPE;m.linkname='/etc/passwd'
            archive.addfile(m)
        buffer.seek(0)
        with tarfile.open(fileobj=buffer) as archive,pytest.raises(ValueError,match='unsafe'):
            _safe_members(archive,'provider')
