import subprocess
import sys
from pathlib import Path


def test_tokenizer_import_suppresses_jieba_syntax_warnings():
    repo_root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            sys.executable,
            "-W",
            "error::SyntaxWarning",
            "-c",
            (
                "import sys; "
                "from astrbot.core.knowledge_base.retrieval.tokenizer import tokenize_text; "
                "assert 'jieba' not in sys.modules; "
                "assert tokenize_text('中文分词测试', set())"
            ),
        ],
        capture_output=True,
        cwd=repo_root,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
