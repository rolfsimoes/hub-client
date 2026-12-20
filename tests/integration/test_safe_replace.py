import pytest

from hubclient import auth
from hubclient.contents import CHUNK_SIZE, ContentsError, JupyterContents, StreamingUpload
from hubclient.http import HttpClient
from hubclient.transport import ConnectionTransport
from tests.support.fake_jupyter import TOKEN

pytestmark = pytest.mark.integration

OLD = b"old content"
NEW = bytes(range(256)) * (3 * CHUNK_SIZE // 256)


async def contents_client(service):
    client = HttpClient(
        transport=ConnectionTransport(ssl_context=service.client_ssl_context, timeout=2)
    )
    xsrf = await auth.xsrf_cookie(client, service.base_url, TOKEN)
    return JupyterContents(client, service.base_url, TOKEN, xsrf)


def puts_to(service, name):
    suffix = "/api/contents/" + name
    return [e for e in service.transcript.http if e.method == "PUT" and e.path.endswith(suffix)]


async def test_replacing_a_3_mib_file_goes_through_part_and_old_names(fake_jupyter):
    fake_jupyter.reset({"files": {"big.bin": OLD}})
    contents = await contents_client(fake_jupyter)
    upload = StreamingUpload(contents, "big.bin")
    await upload.write(0, NEW)
    assert fake_jupyter.file_bytes("big.bin") == OLD
    await upload.finish()

    assert fake_jupyter.file_bytes("big.bin") == NEW
    assert fake_jupyter.file_paths() == ["big.bin"]
    assert puts_to(fake_jupyter, "big.bin") == []
    assert [e.method for e in fake_jupyter.transcript.http].count("PATCH") == 2


async def test_replacing_a_3_mib_file_with_the_second_rename_refused_keeps_the_old_file(
    fake_jupyter,
):
    fake_jupyter.reset(
        {
            "files": {"big.bin": OLD},
            "fail_contents": [("PATCH", r"big\.bin\.[0-9a-f]{8}\.part", 500)],
        }
    )
    contents = await contents_client(fake_jupyter)
    upload = StreamingUpload(contents, "big.bin")
    await upload.write(0, NEW)
    with pytest.raises(ContentsError) as info:
        await upload.finish()

    assert info.value.status == 500
    assert fake_jupyter.file_bytes("big.bin") == OLD
    assert fake_jupyter.file_paths() == ["big.bin"]
