"""版本一致性守护测试（root 所有）。

防止"代码说 1.1.0、包元数据说 1.0.0、变更记录里没有这一版"这类**版本漂移**。
三处版本必须同时成立：``pyproject.toml``、``pulse.__version__``、``CHANGELOG.md``。

2026-12-04 起再加三道闸：README 的版本声明、任务板 TASKS.md 的版本声明、
媒体库契约的标题/页眉/变更记录三者一致——它们此前都漂过（README 停在 1.22.0、
TASKS 停在 1.21.0、MEDIA_LIBRARY 标题 v1.7.3 而页眉 v1.7.2）。
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pulse
from pulse.shared.models import CONTRACT_VERSION

REPO_ROOT = Path(__file__).resolve().parents[3]
PYPROJECT = REPO_ROOT / "pyproject.toml"
CHANGELOG = REPO_ROOT / "CHANGELOG.md"
README = REPO_ROOT / "README.md"
TASKS = REPO_ROOT / "pulse" / "tasks" / "TASKS.md"
MEDIA_CONTRACT = REPO_ROOT / "pulse" / "contracts" / "MEDIA_LIBRARY.md"


def _pyproject_version() -> str:
    with PYPROJECT.open("rb") as fh:
        return tomllib.load(fh)["project"]["version"]


def _read(path: Path) -> str:
    assert path.is_file(), f"缺少 {path.name}"
    return path.read_text(encoding="utf-8")


def test_package_version_matches_pyproject() -> None:
    """`pulse.__version__` 与包元数据版本一致。"""
    assert pulse.__version__ == _pyproject_version()


def test_version_is_semver() -> None:
    """产品版本必须是 `MAJOR.MINOR.PATCH` 三段数字。"""
    parts = pulse.__version__.split(".")
    assert len(parts) == 3, f"版本号不是三段式：{pulse.__version__}"
    assert all(part.isdigit() for part in parts), f"版本号含非数字段：{pulse.__version__}"


def test_changelog_documents_current_version() -> None:
    """每个已发布版本都必须在 CHANGELOG 中有对应标题。"""
    assert CHANGELOG.is_file(), "缺少 CHANGELOG.md"
    text = CHANGELOG.read_text(encoding="utf-8")
    assert f"## [{pulse.__version__}]" in text, f"CHANGELOG.md 未记录版本 {pulse.__version__}"


def test_contract_version_is_frozen_baseline() -> None:
    """契约版本与冻结基线一致；升版须由 root 同步契约文末变更记录。"""
    assert CONTRACT_VERSION == "1.1"


def test_version_module_exports() -> None:
    """`pulse.__all__` 必须导出产品版本与契约版本，且两者取值一致。"""
    assert "__version__" in pulse.__all__
    assert "__contract_version__" in pulse.__all__
    assert isinstance(pulse.__contract_version__, str)
    assert pulse.__contract_version__ == CONTRACT_VERSION


def test_readme_declares_current_version() -> None:
    """README 顶部与版本表必须写着当前版本，不能停留在旧版本（漂过 1.22.0）。"""
    text = _read(README)

    header = re.search(r"\*\*当前版本：V(\d+\.\d+\.\d+)\*\*", text)
    assert header, "README 顶部缺少「**当前版本：Vx.y.z**」声明"
    assert header.group(1) == pulse.__version__, (
        f"README 顶部写的是 V{header.group(1)}，实际是 {pulse.__version__}"
    )

    table = re.search(r"\|\s*产品版本\s*\|\s*\*\*(\d+\.\d+\.\d+)\*\*", text)
    assert table, "README 版本表缺少「产品版本」一行"
    assert table.group(1) == pulse.__version__, (
        f"README 版本表写的是 {table.group(1)}，实际是 {pulse.__version__}"
    )


def test_tasks_board_declares_current_version() -> None:
    """任务板「当前状态」的版本声明必须与代码一致（漂过 V1.21.0）。"""
    text = _read(TASKS)
    header = re.search(r"产品版本 V(\d+\.\d+\.\d+)", text)
    assert header, "TASKS.md「当前状态」缺少「产品版本 Vx.y.z」声明"
    assert header.group(1) == pulse.__version__, (
        f"TASKS.md 写的是 V{header.group(1)}，实际是 {pulse.__version__}"
    )


def test_readme_and_contracts_agree_on_versions() -> None:
    """README 里的接口/媒体库契约版本，必须与代码和契约文件一致。"""
    readme = _read(README)

    contract = re.search(r"\|\s*接口契约版本\s*\|\s*\*\*(\d+\.\d+)\*\*", readme)
    assert contract, "README 版本表缺少「接口契约版本」一行"
    assert contract.group(1) == CONTRACT_VERSION, (
        f"README 写接口契约 {contract.group(1)}，实际是 {CONTRACT_VERSION}"
    )

    media = re.search(r"\|\s*媒体库契约版本\s*\|\s*\*\*(\d+\.\d+\.\d+)\*\*", readme)
    assert media, "README 版本表缺少「媒体库契约版本」一行"

    media_title = re.search(r"媒体资产库与召回策略契约 v(\d+\.\d+\.\d+)", _read(MEDIA_CONTRACT))
    assert media_title, "MEDIA_LIBRARY.md 标题里缺少契约版本"
    assert media.group(1) == media_title.group(1), (
        f"README 写媒体库契约 {media.group(1)}，契约文件标题是 {media_title.group(1)}"
    )


def test_media_contract_header_matches_title_and_changelog() -> None:
    """媒体库契约的标题、页眉「最近升版」、文末变更记录必须同一个版本。"""
    text = _read(MEDIA_CONTRACT)

    title = re.search(r"媒体资产库与召回策略契约 v(\d+\.\d+\.\d+)", text)
    assert title, "MEDIA_LIBRARY.md 标题里缺少契约版本"
    version = title.group(1)

    header = re.search(r"最近升版：\d{4}-\d{2}-\d{2}（v(\d+\.\d+\.\d+)）", text)
    assert header, "MEDIA_LIBRARY.md 页眉缺少「最近升版：日期（vx.y.z）」"
    assert header.group(1) == version, (
        f"标题是 v{version}，页眉「最近升版」写的是 v{header.group(1)}"
    )

    assert f"| {version} |" in text, f"MEDIA_LIBRARY.md 变更记录里没有 v{version} 这一行"
