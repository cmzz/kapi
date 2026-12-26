"""templates 模块测试（kapi spec 模板与 cwd 契约）。"""

from __future__ import annotations

from kapi import templates


def test_template_version_defined():
    assert isinstance(templates.TEMPLATE_VERSION, str)
    assert templates.TEMPLATE_VERSION.count(".") >= 1


def test_spawn_prompt_is_thin_and_points_to_file():
    s = templates.render_spawn_prompt(
        phase="spec_write",
        change_id="add-foo",
        prompt_file="/tmp/run/spec-add-foo/spec-write.prompt.md",
    )
    assert "/tmp/run/spec-add-foo/spec-write.prompt.md" in s
    assert "add-foo" in s
    assert "Read" in s
    assert "RESULT" in s
    assert len(s) < 600


def test_spawn_prompt_with_extension():
    s = templates.render_spawn_prompt(
        phase="spec_fix",
        change_id="add-foo",
        prompt_file="/tmp/p.md",
        extension="保留原有函数签名",
    )
    assert "保留原有函数签名" in s
    assert "追加约束" in s


def _all_rendered_prompts(repo_root: str) -> dict[str, str]:
    return {
        "spec_interrogator": templates.render_spec_interrogator("c", "/b", repo_root),
        "spec_writer": templates.render_spec_writer("c", "/b", repo_root),
        "spec_fixer": templates.render_spec_fixer("c", 1, "/b", repo_root, "F1\n"),
    }


def test_cwd_contract_injected_into_all_templates():
    repo_root = "/tmp/wt-x"
    for name, text in _all_rendered_prompts(repo_root).items():
        assert text.count("## 工作目录契约") == 1, name
        assert f'git -C "{repo_root}" rev-parse --show-toplevel' in text, name
        assert "notes=cwd-mismatch" in text, name


def test_cwd_contract_precedes_task_inputs():
    for name, text in _all_rendered_prompts("/tmp/wt-y").items():
        contract_pos = text.index("## 工作目录契约")
        for marker in ("## 必读输入", "## Review Findings", "## 上一轮已签发"):
            if marker in text:
                assert contract_pos < text.index(marker), (name, marker)


def test_cwd_contract_uses_literal_repo_root():
    text = templates.cwd_contract_md("/abs/wt-z")
    assert "/abs/wt-z" in text
    assert "{repo_root}" not in text
