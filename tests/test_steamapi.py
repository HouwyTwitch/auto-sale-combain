"""Эталоны получены из google.protobuf и aiosteampy 0.7.21."""

from combain import steamapi as s
from combain.net import make_session

from .conftest import SECRET


def test_guard_code_and_keys():
    assert s.two_factor_code("MTIzNDU2Nzg5MDEyMzQ1Njc4OTA=", 1700000000) == "R87JJ"
    assert s.confirmation_key(SECRET, "allow", 1700000000) == "+DyBq65u5ZJKRi75PrLwE9vklmc="


def test_login_request_bytes():
    assert s.encode_begin_auth("user", "QUJD", 123456789012, "UA").hex() == (
        "1204757365721a0451554a442094b4e4f4cb03280138014209436f6d6d756e6974794a060a02554110025808")


def test_protobuf_decode_all_wire_types():
    data = (s.pb_encode([(1, 2**64 - 1), (2, b"xyz")]) + b"\x1d\x00\x00\xa0\x40"  # поле 3, float
            + s.pb_encode([(4, b"nested"), (5, 76561198000000000)]))
    out = s.pb_decode(data)
    assert out[1] == 2**64 - 1 and out[2] == b"xyz" and out[5] == 76561198000000000


async def test_cookies_roundtrip_keeps_only_steam():
    async with make_session() as a, make_session() as b:
        s.set_cookie(a, s.COMMUNITY, "steamLoginSecure", "1%7C%7Cabc")
        s.set_cookie(a, s.URL("https://api.buff.market/"), "session", "buff")
        s.restore_cookies(b, s.dump_cookies(a))
        assert s.get_cookie(b, s.COMMUNITY, "steamLoginSecure") == "1%7C%7Cabc"
        assert not s.get_cookie(b, s.URL("https://api.buff.market/"), "session")
