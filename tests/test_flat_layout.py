import json
import os
import pytest

from humblebundle_downloader.cli import parse_args
from humblebundle_downloader.download_library import (
    DownloadLibrary,
    _canonical_key,
    _flat_bundle_name,
)


def test_flat_bundle_name_matches_existing_conventions():
    assert (
        _flat_bundle_name("Humble Book Bundle: All-in-One Python by Packt")
        == "all-in-one_python_by_packt"
    )
    assert (
        _flat_bundle_name("Humble Book Bundle All-in-One Python by Packt")
        == "all-in-one_python_by_packt"
    )
    assert (
        _flat_bundle_name("Humble Tech Book Bundle: Big Data & IoT by River Publishers")
        == "big_data_&_iot_by_river_publishers"
    )
    assert (
        _flat_bundle_name("Humble Book Bundle: Cloud Infrastructure & Operations by O'Reilly")
        == "cloud_infrastructure_&_operations_by_o'reilly"
    )
    assert (
        _flat_bundle_name("Stand With Ukraine Bundle") == "stand_with_ukraine_bundle"
    )
    assert _flat_bundle_name("CameraBag Photo") == "camerabag_photo"


def test_resolve_bundle_folder_reuses_existing_dirs(tmp_path):
    (tmp_path / "programming_languages_by_oreilly").mkdir()
    (tmp_path / "infrastructure_&_ops_by_o'reilly").mkdir()
    (tmp_path / "infrastructure_and_ops_by_o'reilly").mkdir()
    (tmp_path / "boards_&_coding_by_make_co").mkdir()
    (tmp_path / "javabypackt!").mkdir()

    dl = DownloadLibrary(str(tmp_path), flat_layout=True)
    dl._index_existing_dirs()

    assert dl._resolve_bundle_folder(
        "Humble Book Bundle: Programming Languages by O'Reilly"
    ) == ("programming_languages_by_oreilly", True)
    assert dl._resolve_bundle_folder(
        "Humble Book Bundle: Infrastructure & Ops by O'Reilly"
    ) == ("infrastructure_&_ops_by_o'reilly", True)
    assert dl._resolve_bundle_folder(
        "Humble Book Bundle: Infrastructure and Ops by O'Reilly"
    ) == ("infrastructure_and_ops_by_o'reilly", True)
    assert dl._resolve_bundle_folder(
        "Humble Book Bundle: Boards & Coding by Make: Co."
    ) == ("boards_&_coding_by_make_co", True)
    assert dl._resolve_bundle_folder("Humble Book Bundle: Java by Packt!") == (
        "javabypackt!",
        True,
    )
    assert dl._resolve_bundle_folder("Humble Book Bundle: Brand New 2026") == (
        "brand_new_2026",
        False,
    )


def test_skip_existing_file_and_extracted_dir(tmp_path):
    bundle_dir = tmp_path / "devops_by_packt"
    bundle_dir.mkdir()
    existing_pdf = bundle_dir / "automateit.pdf"
    existing_pdf.write_bytes(b"pdf-content")
    (bundle_dir / "deployingandrunningdockercontainers_video").mkdir()

    dl = DownloadLibrary(
        str(tmp_path), flat_layout=True, skip_existing=True, dry_run=False
    )
    dl.cache_file = str(tmp_path / ".cache.json")
    dl.cache_data = {}

    with pytest.raises(FileExistsError):
        dl._check_cache_and_download(
            "order1:automateit.pdf",
            "https://example.invalid/automateit.pdf",
            str(bundle_dir),
            "automateit.pdf",
        )
    with pytest.raises(FileExistsError):
        dl._check_cache_and_download(
            "order1:deployingandrunningdockercontainers_video.zip",
            "https://example.invalid/deployingandrunningdockercontainers_video.zip",
            str(bundle_dir),
            "deployingandrunningdockercontainers_video.zip",
        )

    cache = json.loads((tmp_path / ".cache.json").read_text())
    assert cache["order1:automateit.pdf"] == {"existing_on_disk": "file"}
    assert cache["order1:deployingandrunningdockercontainers_video.zip"] == {
        "existing_on_disk": "extracted_dir"
    }


def test_dry_run_does_not_write_cache_or_download(tmp_path):
    bundle_dir = tmp_path / "devops_by_packt"
    bundle_dir.mkdir()
    (bundle_dir / "automateit.pdf").write_bytes(b"pdf-content")

    dl = DownloadLibrary(
        str(tmp_path), flat_layout=True, skip_existing=True, dry_run=True
    )
    dl.cache_file = str(tmp_path / ".cache.json")
    dl.cache_data = {}

    with pytest.raises(FileExistsError):
        dl._check_cache_and_download(
            "order1:automateit.pdf",
            "https://example.invalid/automateit.pdf",
            str(bundle_dir),
            "automateit.pdf",
            expected_size=11,
        )

    res = dl._check_cache_and_download(
        "order1:missing.epub",
        "https://example.invalid/missing.epub",
        str(bundle_dir),
        "missing.epub",
        expected_size=1024,
    )
    assert res is False
    assert not (tmp_path / ".cache.json").exists()
    assert dl._stats["files_skipped_disk"] == 1
    assert dl._stats["files_to_download"] == 1
    assert dl._stats["bytes_to_download"] == 1024


def test_cookie_file_accepts_bare_value(tmp_path):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text('"eyJ0ZXN0IjoxfQ=="\n')
    dl = DownloadLibrary(str(tmp_path), cookie_path=str(cookie_file))
    assert dl.session.headers["cookie"] == '_simpleauth_sess="eyJ0ZXN0IjoxfQ=="'


def test_cli_new_flags():
    args = parse_args(
        ["-l", "/tmp/lib", "-c", "cookies.txt", "--flat", "--skip-existing", "--dry-run"]
    )
    assert args.flat is True
    assert args.skip_existing is True
    assert args.dry_run is True


def test_parse_v2_bundle_items_from_rsc():
    payload = '1c:["$","div",null,{"bundleItems":[{"id":"11111111-1111-1111-1111-111111111111","productEntitlementId":"11111111-1111-1111-1111-111111111111","title":"Humble Book Bundle: Python by Packt"}]}]\n'
    html = f'<script>self.__next_f.push([1,{json.dumps(payload)}])</script>'
    bundles = DownloadLibrary._parse_v2_bundle_items(html)
    assert bundles == [
        {
            "id": "11111111-1111-1111-1111-111111111111",
            "title": "Humble Book Bundle: Python by Packt",
        }
    ]


def test_parse_v2_bundle_detail_from_rsc():
    detail = {
        "type": "bundle",
        "title": "Humble Book Bundle: DevOps by Packt",
        "children": [
            {
                "id": "22222222-2222-2222-2222-222222222222",
                "title": "Automate It!",
                "downloads": [
                    {
                        "key": "automateit_ebook",
                        "platform": "ebook",
                        "downloadStruct": [
                            {
                                "fileSize": 1234,
                                "url": {"web": "automateit.pdf"},
                            }
                        ],
                    }
                ],
            }
        ],
    }
    payload = f"1f:{json.dumps(detail)}\n"
    html = f'<script>self.__next_f.push([1,{json.dumps(payload)}])</script>'
    title, ents = DownloadLibrary._parse_v2_bundle_detail(html)
    assert title == "Humble Book Bundle: DevOps by Packt"
    assert len(ents) == 1
    assert ents[0]["id"] == "22222222-2222-2222-2222-222222222222"


def test_discover_v2_sign_action_id_minified(tmp_path, monkeypatch):
    dl = DownloadLibrary(str(tmp_path))

    class FakeResp:
        text = 'let V=(0,x.createServerReference)("704f90e8b9ee18edf1a5f06e9b7cbfcf1404f6b2bf",x.callServer,void 0,x.findSourceMapURL,"getSignedUrlsForEntitlements");'

    monkeypatch.setattr(dl.session, "get", lambda url, timeout=20: FakeResp())
    html = '<script src="/_next/static/chunks/abc123.js"></script>'
    assert (
        dl._discover_v2_sign_action_id(html)
        == "704f90e8b9ee18edf1a5f06e9b7cbfcf1404f6b2bf"
    )
