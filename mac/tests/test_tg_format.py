from vault_bridge.tg_format import LIMIT, inline, to_messages


def test_inline_basic_markup():
    assert inline("**b** *i* ~~s~~ `x<y`") == "<b>b</b> <i>i</i> <s>s</s> <code>x&lt;y</code>"


def test_inline_links_and_wikilinks():
    out = inline("see [doc](https://a.io/x_y_z) and [[Note|alias]] and [[Other#Head]]")
    assert '<a href="https://a.io/x_y_z">doc</a>' in out
    assert "alias" in out and "Other" in out and "[[" not in out


def test_bare_url_underscores_not_italic():
    out = inline("https://ex.com/a_b_c")
    assert "<i>" not in out and "a_b_c" in out


def test_snake_case_not_italic():
    assert "<i>" not in inline("my_var_name")


def test_html_is_escaped():
    assert inline("<script>&") == "&lt;script&gt;&amp;"


def test_blocks_render():
    md = "---\ntags: x\n---\n# Title\n\n- [ ] todo\n- [x] done\n- item\n\n```py\nif a<b: pass\n```\n> [!note] Heads\n> body"
    (msg,) = to_messages(md)
    assert "tags" not in msg
    assert "<b>Title</b>" in msg
    assert "☐ todo" in msg and "☑ done" in msg and "• item" in msg
    assert '<pre><code class="language-py">if a&lt;b: pass</code></pre>' in msg
    assert "<blockquote><b>Heads</b>\nbody</blockquote>" in msg


def test_long_note_is_split_within_limit():
    md = "\n\n".join(f"Параграф {i} " + "слово " * 80 for i in range(60))
    msgs = to_messages(md, header="<b>H</b>")
    assert len(msgs) > 1
    assert all(len(m.encode("utf-16-le")) // 2 <= LIMIT for m in msgs)
    assert msgs[0].startswith("<b>H</b>")


def test_huge_single_line_and_code_split():
    md = "x" * 10000 + "\n\n```\n" + "\n".join("line" * 50 for _ in range(200)) + "\n```"
    msgs = to_messages(md)
    assert all(len(m.encode("utf-16-le")) // 2 <= LIMIT for m in msgs)
    for m in msgs:
        assert m.count("<pre>") == m.count("</pre>")
