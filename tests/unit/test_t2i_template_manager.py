from pathlib import Path

import pytest

from astrbot.core.utils.t2i import template_manager
from astrbot.core.utils.t2i.local_strategy import HtmlRenderer
from astrbot.core.utils.t2i.template_manager import TemplateManager


@pytest.fixture
def template_paths(tmp_path: Path, monkeypatch):
    root = tmp_path / "root"
    builtin_dir = root / "astrbot" / "core" / "utils" / "t2i" / "template"
    builtin_dir.mkdir(parents=True)
    data_dir = tmp_path / "data"
    for filename in TemplateManager.CORE_TEMPLATES:
        (builtin_dir / filename).write_text(f"builtin {filename}", encoding="utf-8")

    monkeypatch.setattr(template_manager, "get_astrbot_path", lambda: str(root))
    monkeypatch.setattr(
        template_manager, "get_astrbot_data_path", lambda: str(data_dir)
    )
    return builtin_dir, data_dir / "t2i_templates"


def test_template_manager_does_not_copy_builtin_templates(template_paths):
    builtin_dir, user_dir = template_paths

    manager = TemplateManager()

    assert not (user_dir / "base.html").exists()
    assert manager.get_template("base") == (builtin_dir / "base.html").read_text(
        encoding="utf-8"
    )


def test_template_manager_keeps_explicit_core_override(template_paths):
    _, user_dir = template_paths
    user_dir.mkdir(parents=True)
    (user_dir / "base.html").write_text("custom template", encoding="utf-8")

    manager = TemplateManager()

    assert manager.get_template("base") == "custom template"


def test_reset_default_template_removes_core_overrides_only(template_paths):
    _, user_dir = template_paths
    user_dir.mkdir(parents=True)
    (user_dir / "base.html").write_text("custom base", encoding="utf-8")
    (user_dir / "custom.html").write_text("custom", encoding="utf-8")
    manager = TemplateManager()

    manager.reset_default_template()

    assert manager.get_template("base") == "builtin base.html"
    assert manager.get_template("custom") == "custom"


def test_shiki_runtime_is_supplied_only_when_needed_and_outside_template() -> None:
    """Keep plain replies small and code templates cacheable."""
    prepare = HtmlRenderer._prepare_template_sync
    base = (Path(template_manager.__file__).parent / "template/base.html").read_text(
        encoding="utf-8"
    )
    plain = {"text": "Some **Markdown** with `inline code`"}
    code = {"text": "```python\nprint(42)\n```", "version": "v1"}
    assert prepare("{{ text }}", code) == ("{{ text }}", code)

    plain_template, plain_data = prepare(base, plain)
    assert plain_template == base
    assert "shiki_runtime" not in plain_data
    assert "rendered_html" in plain_data

    template, data = prepare(base, code)
    placeholder = (
        '<script id="astrbot-t2i-shiki-runtime">{{ shiki_runtime | safe }}</script>'
    )
    assert template == base.replace("</head>", f"{placeholder}</head>")
    runtime = data["shiki_runtime"]
    assert "AstrBotT2IShiki" in runtime
    assert data["text"] == code["text"]
    assert "rendered_html" in data

    explicit = "<script>{{- shiki_runtime | safe -}}</script>"
    assert prepare(explicit, plain) == (explicit, {**plain, "shiki_runtime": runtime})

    # Caller-provided shiki_runtime must not override the trusted bundle,
    # and insertion inside a Jinja raw block must close/reopen the raw block.
    raw_tmpl = "{% raw %}<head></head>{% endraw %}AstrBotT2IShiki"
    raw_prepared, raw_data = prepare(
        raw_tmpl, {"text": "```py\n1\n```", "shiki_runtime": "alert(1)"}
    )
    assert f"{{% endraw %}}{placeholder}{{% raw %}}</head>" in raw_prepared
    assert raw_data["shiki_runtime"] == runtime

    nested_blockquote = {"text": "> >     indented code"}
    assert prepare(base, nested_blockquote)[0] != base

    for markdown in (
        "intro\n>     x = 1",
        "\n>     x = 1",
        "# heading\n>     x = 1",
        "- item\n>     x = 1",
        "-     code = 1",
        "1.     code = 1",
        "> -     code = 1",
        "- >     code = 1",
    ):
        assert prepare(base, {"text": markdown})[0] != base

    assert prepare(base, {"text": "just     spaces"})[0] == base


def test_builtin_base_template_stays_offline():
    content = (
        (
            Path(__file__).resolve().parents[2]
            / "astrbot"
            / "core"
            / "utils"
            / "t2i"
            / "template"
            / "base.html"
        )
        .read_text(encoding="utf-8")
        .replace("\r\n", "\n")
    )

    assert "https://fonts.googleapis.com" not in content
    assert "cdn.jsdelivr.net" not in content
    assert 'src="http' not in content
    assert 'href="http' not in content
    assert "{{ rendered_html | safe }}" in content
    assert "markdown-source" not in content
    assert "marked.min.js" not in content


def test_internal_help_template_is_not_selectable_for_generic_rendering():
    from astrbot.core.utils.t2i.template_manager import public_template_name

    assert public_template_name("astrbot_help") == "base"
    assert public_template_name("AstrBot_Help") == "base"
    assert public_template_name(" ASTRBOT_HELP ") == "base"
    assert public_template_name("custom") == "custom"
    assert public_template_name(None) == "base"


@pytest.mark.asyncio
async def test_t2i_service_rejects_internal_template_as_active():
    from astrbot.dashboard.services.t2i_service import T2iService, T2iServiceError

    service = T2iService.__new__(T2iService)

    for name in ("astrbot_help", "AstrBot_Help", " ASTRBOT_HELP "):
        with pytest.raises(T2iServiceError):
            await service.set_active_template(name)


def test_user_template_path_rejects_drive_relative_and_dot_names(template_paths):
    _, user_dir = template_paths
    manager = TemplateManager()

    for name in ("", ".", "..", "C:foo", "a/b", "a\\b", "a\x00b"):
        with pytest.raises(ValueError):
            manager._get_user_template_path(name)

    assert manager._get_user_template_path("demo").parent == user_dir.resolve()
