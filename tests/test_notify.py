"""Long Telegram messages are split instead of being refused (evening review, Nov-Dec 2026)."""
import io
import json
import urllib.error
import urllib.parse

from kitebot.notify import LIMIT, send, split_message


def _opener(sent, fail_on=None):
    def op(req, timeout=0):
        sent.append(urllib.parse.parse_qs(req.data.decode())["text"][0])
        if len(sent) == fail_on:
            raise urllib.error.HTTPError("u", 400, "Bad Request", {}, io.BytesIO(
                json.dumps({"ok": False, "description": "Bad Request: message is too long"}).encode()))
        return io.BytesIO(b'{"ok": true}')
    return op


def test_short_message_is_unchanged():
    assert split_message("<b>hi</b>\n\nthere") == ["<b>hi</b>\n\nthere"]


def test_long_review_is_sent_in_parts_with_nothing_lost():
    text = "<b>review</b>\n" + "\n".join(f"• <b>L{i}</b> " + "word " * 60 + "&amp; end" for i in range(20))
    sent = []
    assert send(text, "t", "1", _opener(sent))
    assert len(sent) > 1 and all(len(p) <= LIMIT for p in sent)
    assert "\n".join(sent) == text
    assert all(p.count("<b>") == p.count("</b>") for p in sent)


def test_one_very_long_line_is_cut_at_spaces():
    parts = split_message("word " * 2000)
    assert all(len(p) <= LIMIT for p in parts)
    assert " ".join(parts).split() == ["word"] * 2000
    assert "".join(split_message("x" * 9000)) == "x" * 9000


def test_failed_part_is_reported_and_the_rest_still_sent(capsys):
    sent = []
    assert not send("\n".join(["a" * 3000] * 3), "secret-token", "1", _opener(sent, fail_on=1))
    out = capsys.readouterr().out
    assert len(sent) == 3 and "message is too long" in out and "secret-token" not in out
