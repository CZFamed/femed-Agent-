"""接线默认值：运行期数据目录不能跟着当前工作目录跑。"""

from __future__ import annotations

from pulse.api.wiring import DATA_DIR_ENV, build_service_app, default_data_dir
from pulse.services.content import ContentService
from pulse.services.identity import IdentityService


def test_default_data_dir_prefers_environment(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "自定义数据"))
    assert default_data_dir() == tmp_path / "自定义数据"


def test_default_data_dir_is_repo_root_not_cwd(tmp_path, monkeypatch) -> None:
    """从别的目录启动时仍落在仓库根：台账只有一份，不会出现"换个目录就丢记录"。"""
    monkeypatch.delenv(DATA_DIR_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    resolved = default_data_dir()
    assert (resolved / "pyproject.toml").is_file()
    assert resolved != tmp_path


def test_service_app_review_ledger_follows_data_dir(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "数据"))
    workdir = tmp_path / "从别处启动"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    app = build_service_app(content=ContentService(), identity=IdentityService())

    expected = tmp_path / "数据" / "publish_review.sqlite3"
    assert app.review.ledger.path == expected
    assert expected.is_file()
    # 当前工作目录里不应该多出一个 .pulse/
    assert not (workdir / ".pulse").exists()


def test_explicit_review_ledger_path_wins(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(DATA_DIR_ENV, str(tmp_path / "数据"))
    explicit = tmp_path / "指定" / "review.sqlite3"

    app = build_service_app(
        content=ContentService(), identity=IdentityService(), review_ledger_path=explicit
    )

    assert app.review.ledger.path == explicit
