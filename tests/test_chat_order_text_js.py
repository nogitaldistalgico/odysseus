"""The complete text of an order is folded away below its question.

Only a ```bestelltext directly under ```antworten and ```text; the content is
never shortened or changed."""
import html

import pytest

from tests.test_markdown_rendering_js import _run_markdown_case, node_available  # noqa: F401

ASK = "**2 pictures: create?**\n```antworten\ncreate\nrather not\n```\n"
SHORT = "```text\n-> 2 pictures\n```\n"
LONG = "\n".join(f"{i}) A walk in the fog, \"quoted\" <b>& more</b>" for i in range(200))
FULL = f"```bestelltext\n{LONG}\n```\n"
FOLD = '<details class="ody-full-text"><summary>Show full text</summary><pre>'

pytestmark = pytest.mark.usefixtures("node_available")


@pytest.mark.parametrize("between", ["", "\n", " \n\n"])
@pytest.mark.parametrize("render", ["mod.mdToHtml(input)", "mod.mdToHtml(mod.squashOutsideCode(input))",
                                    "mod.processWithThinking(mod.squashOutsideCode(input))"])
def test_the_full_text_is_folded_and_complete(between, render):
    out = _run_markdown_case(ASK + between + SHORT + between + FULL + "_Or say what should change._", render)
    assert out.count(FOLD) == 1 and out.count("<details") == 1 and "___CODE_BLOCK_" not in out
    before, rest = out.split(FOLD)
    folded, after = rest.split("</details>")
    assert html.unescape(folded.split("<code", 1)[1].split(">", 1)[1].split("</code>")[0]) == LONG
    assert "-&gt; 2 pictures" in before and "should change" in after


@pytest.mark.parametrize("text", [
    FULL, SHORT + FULL, ASK + FULL, ASK + "Words.\n" + SHORT + FULL, ASK + SHORT + "Words.\n" + FULL,
    SHORT + ASK + FULL, ASK + SHORT + "```python\nx\n```\n" + FULL, ASK + SHORT, ASK + SHORT + "```bestelltext\nstill com",
])
def test_anywhere_else_it_is_a_normal_block(text):
    assert "<details" not in _run_markdown_case(text)


def test_every_question_of_a_message_is_folded():
    assert _run_markdown_case((ASK + SHORT + FULL) * 2).count(FOLD) == 2
