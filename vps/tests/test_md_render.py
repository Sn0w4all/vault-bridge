from bridge.md_render import Entity, entities_to_md


def test_nested_and_utf16_offsets():
    # "😀 " is 3 UTF-16 units; bold covers "жирный курсив", italic covers "курсив".
    text = "😀 жирный курсив и ссылка"
    ents = [
        Entity("bold", 3, 13),
        Entity("italic", 10, 6),
        Entity("text_link", 19, 6, url="https://a.io"),
    ]
    assert entities_to_md(text, ents) == "😀 **жирный *курсив*** и [ссылка](https://a.io)"


def test_pre_and_plain_entities():
    text = "code here #tag"
    ents = [Entity("pre", 0, 9, language="py"), Entity("hashtag", 10, 4)]
    assert entities_to_md(text, ents) == "\n```py\ncode here\n```\n #tag"


def test_no_entities():
    assert entities_to_md("plain", None) == "plain"
