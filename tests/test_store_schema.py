import sqlite3
import sys

import pytest
from cryptography.exceptions import InvalidTag

from combain import schema
from combain.logs import redact
from combain.store import Store, WrongPassword, derive_key

from .conftest import SECRET, make_account


def test_secrets_are_encrypted_at_rest(db, tmp_path):
    db.save_account(make_account())
    db.save_state("x", "steam_cookies", [{"value": "very-secret-cookie"}])
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("t.db*"))
    for secret in ("steam-pass-1", SECRET, "very-secret-cookie", "trader"):
        assert secret.encode() not in raw


def test_unlock_and_password_change(db, tmp_path):
    db.save_account(make_account())
    db.change_password(derive_key("master-pass", db.salt), derive_key("new-pass", b"n" * 16), b"n" * 16)
    other = Store(tmp_path / "t.db")
    assert other.locked
    with pytest.raises(WrongPassword):
        other.unlock(derive_key("master-pass", other.salt))
    other.unlock(derive_key("new-pass", other.salt))
    assert other.accounts()[0]["password"] == "steam-pass-1"
    other.close()


@pytest.mark.skipif(sys.platform == "win32", reason="в Windows ключ защищает DPAPI")
def test_linux_auto_unlock_needs_key_file(db, tmp_path):
    db.save_account(make_account())
    db.set_auto_unlock(True)
    key = tmp_path / "unlock.key"
    assert key.stat().st_mode & 0o777 == 0o600
    again = Store(tmp_path / "t.db")
    assert again.try_auto_unlock() and len(again.accounts()) == 1
    again.close()
    good = key.read_bytes()
    key.write_bytes(b"x" * 32)
    broken = Store(tmp_path / "t.db")
    with pytest.raises(OSError):
        broken.try_auto_unlock()
    assert broken.locked
    broken.close()
    key.write_bytes(good)
    # В резервную копию этот способ входа не попадает.
    (tmp_path / "copy.db").write_bytes(db.backup())
    copy = Store(tmp_path / "copy.db")
    assert not copy.auto_unlock and not copy.try_auto_unlock()
    copy.close()
    db.set_auto_unlock(False)
    assert not key.exists() and not db.auto_unlock


def test_records_cannot_be_swapped(db, tmp_path):
    """Зашифрованная запись привязана к своему аккаунту."""
    db.save_state("a", "k", 1)
    db.save_state("b", "k", 2)
    raw = sqlite3.connect(tmp_path / "t.db")
    raw.execute("UPDATE state SET payload=(SELECT payload FROM state WHERE account_id='a') WHERE account_id='b'")
    raw.commit()
    raw.close()
    with pytest.raises(InvalidTag):
        db.load_state("b", "k")


def test_backup_opens_with_password(db, tmp_path):
    db.save_account(make_account())
    (tmp_path / "copy.db").write_bytes(db.backup())
    copy = Store(tmp_path / "copy.db")
    copy.unlock(derive_key("master-pass", copy.salt))
    assert len(copy.accounts()) == 1
    copy.close()


def test_deal_status_is_not_rolled_back(db):
    db.record_deal("a", "buff", "1", "new", title="AK-47")
    db.record_deal("a", "buff", "1", "confirmed", offer_id="55")
    db.record_deal("a", "buff", "1", "new", title="AK-47")
    deal = db.deals()[0][0]
    assert (deal["status"], deal["offer_id"], deal["title"]) == ("confirmed", "55", "AK-47")
    assert db.deal_stats(0)["waiting"] == 1


def test_public_view_hides_secrets():
    acc = make_account(proxy="http://user:proxypass@1.2.3.4:80",
                       markets={"csfloat": {"enabled": True, "api_key": "cf-key-123"}})
    text = str(schema.public_view(acc))
    for s in ("steam-pass-1", SECRET, "proxypass", "cf-key-123"):
        assert s not in text
    assert {"steam-pass-1", SECRET, "proxypass", "cf-key-123"} <= schema.secrets_of(acc)


def test_masked_proxy_and_absent_secret_stay_unchanged():
    acc = make_account(proxy="http://user:proxypass@1.2.3.4:80")
    new = schema.apply_patch(acc, {"proxy": schema.public_view(acc)["proxy"], "name": "Другое"})
    assert new["proxy"] == acc["proxy"] and new["password"] == "steam-pass-1" and new["name"] == "Другое"
    assert schema.apply_patch(acc, {"proxy": ""})["proxy"] == ""


@pytest.mark.parametrize("patch,field", [
    ({"steam_id": "123"}, "steam_id"),
    ({"shared_secret": "not base64!"}, "shared_secret"),
    ({"proxy": "ftp://1.2.3.4:1"}, "proxy"),
    ({"proxy": "http://1.2.3.4"}, "proxy"),
    ({"password": ""}, "password"),
    ({"markets": {"csfloat": {"enabled": True}}}, "markets.csfloat.api_key"),
    ({"markets": {"buff": {"game": "chess"}}}, "markets.buff.game"),
    ({"markets": {"buff": {"notif_interval": 0}}}, "markets.buff.notif_interval"),
    ({"markets": {"buff": {"notif_interval": float("nan")}}}, "markets.buff.notif_interval"),
])
def test_validation(patch, field):
    with pytest.raises(schema.ValidationError) as e:
        schema.apply_patch(make_account(), patch)
    assert field in e.value.errors


def test_redaction():
    redact.set_secrets({"hunter2pass"})
    out = redact(
        "x hunter2pass http://u:pw123@h:1 https://a/?access_token=abcdef123&k=QQ%3D&q=1 "
        "eyJhbGciOiJIUzI1.eyJzdWIiOiIx.c2lnbmF0dXJl steamLoginSecure=765%7C%7Czzzzzz"
    )
    for s in ("hunter2pass", "pw123", "abcdef123", "QQ%3D", "eyJ", "zzzzzz"):
        assert s not in out
    assert "&q=1" in out
