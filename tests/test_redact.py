from kitebot.redact import main, redact


def test_tokens_and_own_secrets_are_masked(tmp_path):
    jwt = "eyJ" + "a" * 30 + "." + "b" * 40 + "." + "c" * 20
    line = f"Headers: {{'Authorization': 'Bearer {jwt}', 'X-PrivateKey': 'AbC12xyz'}} user Z123456 Nifty 25,600.5"
    out = redact(line, {"ANGEL_CLIENT_CODE": "Z123456", "HOME": "/home/user"})
    assert jwt not in out and "AbC12xyz" not in out and "Z123456" not in out and "Nifty 25,600.5" in out
    f = tmp_path / "sub" / "log.md"
    f.parent.mkdir()
    f.write_text(line)
    assert main([str(tmp_path)]) == 0 and jwt not in f.read_text()
