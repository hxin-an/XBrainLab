from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.dev.build_docs_portal import PortalBuildError, assemble_portal


def _write_site(
    root: Path,
    *,
    homepage_link: str,
    marker: str,
    include_developer_testing: bool = False,
) -> None:
    (root / "assets/stylesheets").mkdir(parents=True)
    (root / "assets/javascripts/workers").mkdir(parents=True)
    (root / "search").mkdir(parents=True)
    (root / "assets/stylesheets/main.test.min.css").write_text(
        f"/* {marker} */", encoding="utf-8"
    )
    (root / "assets/javascripts/bundle.test.min.js").write_text(
        f"// {marker}", encoding="utf-8"
    )
    (root / "assets/javascripts/workers/search.test.min.js").write_text(
        f"// {marker}", encoding="utf-8"
    )
    (root / "search/search_index.json").write_text(
        json.dumps({"config": {}, "docs": [{"location": "", "title": marker}]}),
        encoding="utf-8",
    )
    homepage_lines = [
        "<!doctype html>",
        '<link rel="stylesheet" href="assets/stylesheets/main.test.min.css" />',
        '<script src="assets/javascripts/bundle.test.min.js"></script>',
        f'<a href="{homepage_link}">{marker}</a>',
    ]
    if include_developer_testing:
        homepage_lines.append('<a href="developer/testing/">Testing</a>')
        testing_dir = root / "developer/testing"
        testing_dir.mkdir(parents=True)
        (testing_dir / "index.html").write_text(
            "<!doctype html><p>Developer testing guide</p>",
            encoding="utf-8",
        )
    (root / "index.html").write_text("\n".join(homepage_lines), encoding="utf-8")


def _write_portal_sites(tmp_path: Path, *, include_developer_testing: bool = True):
    developer = tmp_path / "developer"
    user = tmp_path / "user"
    output = tmp_path / "portal"
    _write_site(
        developer,
        homepage_link="guide/",
        marker="developer",
        include_developer_testing=include_developer_testing,
    )
    _write_site(user, homepage_link="../", marker="user")
    return developer, user, output


def test_assemble_portal_keeps_developer_root_and_isolates_user_assets(
    tmp_path: Path,
) -> None:
    developer, user, output = _write_portal_sites(tmp_path)
    (user / "404.html").write_text(
        '<link rel="icon" href="/assets/images/favicon.png">', encoding="utf-8"
    )
    output.mkdir()
    (output / "stale.txt").write_text("old artifact", encoding="utf-8")

    validation = assemble_portal(developer, user, output)

    assert "developer" in (output / "index.html").read_text(encoding="utf-8")
    assert "user" in (output / "guide/index.html").read_text(encoding="utf-8")
    assert "developer" in (output / "assets/stylesheets/main.test.min.css").read_text(
        encoding="utf-8"
    )
    assert "user" in (output / "guide/assets/stylesheets/main.test.min.css").read_text(
        encoding="utf-8"
    )
    assert not (output / "guide/404.html").exists()
    assert not (output / "stale.txt").exists()
    assert validation.html_pages == 3
    assert validation.local_references == 7
    assert validation.search_documents == 2


def test_assemble_portal_rejects_reserved_route_without_replacing_output(
    tmp_path: Path,
) -> None:
    developer, user, output = _write_portal_sites(tmp_path)
    (developer / "guide").mkdir()
    output.mkdir()
    (output / "keep.txt").write_text("preserved", encoding="utf-8")

    with pytest.raises(PortalBuildError, match="already owns reserved route"):
        assemble_portal(developer, user, output)

    assert (output / "keep.txt").read_text(encoding="utf-8") == "preserved"


def test_assemble_portal_rejects_root_relative_user_asset_url(tmp_path: Path) -> None:
    developer, user, output = _write_portal_sites(tmp_path)
    with (user / "index.html").open("a", encoding="utf-8") as stream:
        stream.write('\n<img src="/assets/images/non-relocatable.png">\n')

    with pytest.raises(PortalBuildError, match="not path-relocatable"):
        assemble_portal(developer, user, output)

    assert not output.exists()


def test_assemble_portal_requires_developer_testing_route(tmp_path: Path) -> None:
    developer, user, output = _write_portal_sites(
        tmp_path, include_developer_testing=False
    )

    with pytest.raises(PortalBuildError, match="developer testing guide"):
        assemble_portal(developer, user, output)

    assert not output.exists()


def test_assemble_portal_requires_homepage_link_to_developer_testing(
    tmp_path: Path,
) -> None:
    developer, user, output = _write_portal_sites(
        tmp_path, include_developer_testing=False
    )
    testing_dir = developer / "developer/testing"
    testing_dir.mkdir(parents=True)
    (testing_dir / "index.html").write_text(
        "<!doctype html><p>Developer testing guide</p>",
        encoding="utf-8",
    )

    with pytest.raises(PortalBuildError, match="homepage does not link"):
        assemble_portal(developer, user, output)

    assert not output.exists()
