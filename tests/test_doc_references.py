"""文档路径引用守卫。

`README.md` 与 `CONTEXT.md` 是"当前状态"文档（领域权威 + 对外说明），它们引用的
仓库路径必须真实存在。ADR 不在此列：ADR 是历史记录，里面出现"删除了某文件"或
已移除的 spec 属于正常的不可变事实，不该被追溯改写。

来历：README 曾写 `tests/test_ast_boundaries.py`，该文件在 560 个提交里**从未存在**
（真实文件是 `tests/test_architecture.py`）。文档不参与 CI，这类错误就会一直躺着。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: 只检查"当前状态"文档。ADR / 计划属历史或任务书，不做存在性约束。
#: 注意 `CONTEXT.md` 被 `.gitignore:45` 忽略（本地个人文档），公开克隆里没有，
#: 因此缺席时跳过而不是失败——守卫在本地能守，在 CI 上不误报。
CURRENT_DOCS = ("README.md", "CONTEXT.md")

#: 抓取 `tests/xxx.py` 这类仓库相对路径；前面不能紧跟路径字符（避免抓到 URL 尾巴）。
PATH_REF = re.compile(
    r"(?<![\w/.-])((?:tests|cvsim|docs|scripts|examples|benchmarks)/[\w./-]+"
    r"\.(?:json|py|js|mjs|md|toml|cfg|ipynb))"
)


def _path_refs(text: str) -> list[str]:
    return sorted(set(PATH_REF.findall(text)))


@pytest.mark.parametrize("name", CURRENT_DOCS)
def test_doc_path_references_exist(name: str) -> None:
    path = ROOT / name
    if not path.exists():  # CONTEXT.md 属 .gitignore:45 的本地文档
        pytest.skip(f"{name} 不在本工作区（本地个人文档，未入库）")
    text = path.read_text(encoding="utf-8")
    refs = _path_refs(text)
    assert refs, f"{name}: 没有抓到任何路径引用，守卫已失效"
    missing = [ref for ref in refs if not (ROOT / ref).exists()]
    assert not missing, f"{name}: 引用了不存在的路径 {missing}"


def test_guard_is_not_vacuous() -> None:
    """反向检查：守卫确实能抓到"引用了不存在的文件"这种回归。"""
    sample = "边界由 `tests/test_ast_boundaries.py` + ADR 守护。"  # 历史回归原文
    refs = _path_refs(sample)
    assert refs == ["tests/test_ast_boundaries.py"]
    assert not (ROOT / refs[0]).exists(), "该路径若真的存在，说明守卫的样例过期了"


def test_readme_no_longer_claims_two_lab_backends() -> None:
    """README 的 Lab 段曾写"Fock/Bosonic 双后端"，实际 `BACKENDS` 是三后端。"""
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "双后端" not in text
    assert "cvsim/lab/schema.py" in text
