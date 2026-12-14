import pytest

from instapostsforge.publishers.instagram import InstagramPublisher, PublishError


class FakeResponse:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.content, self.text = data, status, b"x", str(data)

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def request(self, method, url, params=None, timeout=None):
        self.calls.append((method, url.rsplit("/", 2)[-2:], dict(params)))
        return FakeResponse(self.replies.pop(0))


@pytest.fixture(autouse=True)
def token_env(monkeypatch):
    monkeypatch.setenv("IG_TOKEN", "tok")
    monkeypatch.setenv("IG_USER", "17841")


SETTINGS = {"access_token_env": "IG_TOKEN", "user_id_env": "IG_USER", "api_version": "v23.0"}


def test_publish_creates_container_waits_then_publishes():
    session = FakeSession([{"id": "c1"}, {"status_code": "IN_PROGRESS"}, {"status_code": "FINISHED"}, {"id": "m1"}])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    assert publisher.publish_image("https://x/img.jpg", "hello", "alt") == "m1"
    first = session.calls[0]
    assert first[0] == "POST" and first[1] == ["17841", "media"]
    assert first[2]["image_url"] == "https://x/img.jpg" and first[2]["access_token"] == "tok"
    assert session.calls[-1][1] == ["17841", "media_publish"]


def test_container_error_raises():
    session = FakeSession([{"id": "c1"}, {"status_code": "ERROR"}])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    with pytest.raises(PublishError):
        publisher.publish_image("https://x/img.jpg", "hello")


def test_network_errors_never_show_the_token():
    import requests

    class Broken:
        def request(self, method, url, params=None, timeout=None):
            raise requests.ConnectionError(f"Max retries exceeded with url: {url}?access_token={params['access_token']}")

    publisher = InstagramPublisher(SETTINGS, session=Broken())
    with pytest.raises(PublishError) as info:
        publisher.account()
    assert "tok" not in str(info.value) and info.value.__cause__ is None


def test_publish_carousel_makes_children_then_the_carousel():
    replies = [{"id": "k1"}, {"status_code": "FINISHED"}, {"id": "k2"}, {"status_code": "FINISHED"}, {"id": "car"}, {"status_code": "FINISHED"}, {"id": "m9"}]
    session = FakeSession(replies)
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    assert publisher.publish_carousel(["https://x/1.jpg", "https://x/2.jpg"], "hello", ["one", ""]) == "m9"
    child1, child2 = session.calls[0][2], session.calls[2][2]
    assert child1["is_carousel_item"] == "true" and child1["alt_text"] == "one" and "caption" not in child1
    assert "alt_text" not in child2
    carousel = session.calls[4][2]
    assert carousel["media_type"] == "CAROUSEL" and carousel["children"] == "k1,k2" and carousel["caption"] == "hello"
    assert session.calls[-1][1] == ["17841", "media_publish"]


def test_carousel_child_retries_without_alt_text():
    replies = [{"error": {"message": "Param alt_text is not supported"}}, {"id": "k1"}, {"status_code": "FINISHED"}, {"id": "k2"}, {"status_code": "FINISHED"}, {"id": "car"}, {"status_code": "FINISHED"}, {"id": "m1"}]
    session = FakeSession(replies)
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    assert publisher.publish_carousel(["https://x/1.jpg", "https://x/2.jpg"], "hi", ["one", "two"]) == "m1"
    assert "alt_text" not in session.calls[1][2]


def test_carousel_needs_two_to_ten_photos():
    publisher = InstagramPublisher(SETTINGS, session=FakeSession([]), sleep=lambda s: None)
    with pytest.raises(PublishError, match="2 to 10"):
        publisher.publish_carousel(["https://x/1.jpg"], "hi")


def test_blocked_access_explains_what_to_do_and_is_not_retried():
    session = FakeSession([{"error": {"message": "API access blocked.", "type": "OAuthException", "code": 200}}])
    publisher = InstagramPublisher({**SETTINGS, "user_id_env": "NO_SUCH_VAR"}, session=session, sleep=lambda s: None)
    with pytest.raises(PublishError, match=r"API access blocked\. \(code 200\) Meta refused API access") as err:
        publisher.publish_carousel(["https://x/1.jpg", "https://x/2.jpg"], "hi", ["one", "two"])
    assert "developers.facebook.com" in str(err.value) and len(session.calls) == 1  # one GET me, no blind retries


def test_other_child_errors_are_not_retried_without_alt_text():
    session = FakeSession([{"error": {"message": "Media download has failed.", "code": 9004}}])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    with pytest.raises(PublishError, match="Media download has failed"):
        publisher.publish_carousel(["https://x/1.jpg", "https://x/2.jpg"], "hi", ["one", "two"])
    assert len(session.calls) == 1


def test_expired_token_says_how_to_fix_it():
    session = FakeSession([{"error": {"message": "Error validating access token", "code": 190}}])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    with pytest.raises(PublishError, match="expired or was revoked"):
        publisher.publish_image("https://x/1.jpg", "hi")


class LostReplySession(FakeSession):
    """Instagram publishes, but the reply to media_publish never arrives."""

    def request(self, method, url, params=None, timeout=None):
        if url.endswith("/media_publish"):
            self.calls.append((method, url.rsplit("/", 2)[-2:], dict(params)))
            import requests

            raise requests.ConnectionError("reset")
        return super().request(method, url, params, timeout)


def test_a_lost_publish_reply_is_checked_not_posted_again():
    session = LostReplySession([
        {"id": "c1"}, {"status_code": "FINISHED"},  # container ready
        {"status_code": "PUBLISHED"},  # it did go out
        {"data": [{"id": "m9", "caption": "hello"}, {"id": "m8", "caption": "older"}]},
    ])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    assert publisher.publish_image("https://x/img.jpg", "hello") == "m9"
    assert sum(1 for c in session.calls if c[1][-1] == "media_publish") == 1  # never resent


def test_a_lost_carousel_reply_is_found_by_caption():
    session = LostReplySession([
        {"id": "k1"}, {"status_code": "FINISHED"}, {"id": "k2"}, {"status_code": "FINISHED"},
        {"id": "c1"}, {"status_code": "FINISHED"},
        {"status_code": "PUBLISHED"}, {"data": [{"id": "m5", "caption": "cap"}]},
    ])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    assert publisher.publish_carousel(["https://x/1.jpg", "https://x/2.jpg"], "cap") == "m5"


def test_a_publish_that_did_not_go_out_still_fails():
    session = LostReplySession([{"id": "c1"}, {"status_code": "FINISHED"}, {"status_code": "FINISHED"}])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    with pytest.raises(PublishError, match="could not reach Instagram"):
        publisher.publish_image("https://x/img.jpg", "hello")


def test_a_published_post_that_cannot_be_found_stops_the_run():
    session = LostReplySession([{"id": "c1"}, {"status_code": "FINISHED"}, {"status_code": "PUBLISHED"}, {"data": []}])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    with pytest.raises(PublishError, match="Check Instagram"):
        publisher.publish_image("https://x/img.jpg", "hello")


NOT_READY = {"error": {"message": "Media ID is not available", "code": 9007, "error_subcode": 2207027}}


def test_a_not_ready_carousel_is_published_once_it_is_ready():
    """Instagram can say 9007 right after the carousel reports FINISHED; nothing went out, so wait and try again."""
    waits = []
    session = FakeSession([
        {"id": "k1"}, {"status_code": "FINISHED"}, {"id": "k2"}, {"status_code": "FINISHED"},
        {"id": "car"}, {"status_code": "FINISHED"},
        NOT_READY, {"status_code": "FINISHED"},  # not published, so a second try is safe
        {"id": "m7"},
    ])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=waits.append)
    assert publisher.publish_carousel(["https://x/1.jpg", "https://x/2.jpg"], "hi") == "m7"
    assert sum(1 for c in session.calls if c[1][-1] == "media_publish") == 2
    assert waits[-1] == publisher.publish_delay


def test_not_ready_but_already_published_is_found_not_posted_again():
    session = FakeSession([
        {"id": "c1"}, {"status_code": "FINISHED"},
        NOT_READY, {"status_code": "PUBLISHED"}, {"data": [{"id": "m3", "caption": "hello"}]},
    ])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    assert publisher.publish_image("https://x/img.jpg", "hello") == "m3"
    assert sum(1 for c in session.calls if c[1][-1] == "media_publish") == 1


def test_not_ready_gives_up_after_a_few_tries_and_says_nothing_was_posted():
    publisher = InstagramPublisher(SETTINGS, session=None, sleep=lambda s: None)
    replies = [{"id": "c1"}, {"status_code": "FINISHED"}]
    for _ in range(publisher.publish_attempts):
        replies += [NOT_READY, {"status_code": "FINISHED"}]
    session = FakeSession(replies)
    publisher.http = session
    with pytest.raises(PublishError, match=r"code 9007, subcode 2207027\).*Nothing was posted") as err:
        publisher.publish_image("https://x/img.jpg", "hello")
    assert err.value.code == 9007
    assert sum(1 for c in session.calls if c[1][-1] == "media_publish") == publisher.publish_attempts


def test_other_publish_errors_are_not_tried_again():
    session = FakeSession([{"id": "c1"}, {"status_code": "FINISHED"}, {"error": {"message": "Fatal", "code": 1}}, {"status_code": "FINISHED"}])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    with pytest.raises(PublishError, match="Fatal"):
        publisher.publish_image("https://x/img.jpg", "hello")
    assert sum(1 for c in session.calls if c[1][-1] == "media_publish") == 1


def test_publish_with_location_id_and_fallback():
    session = FakeSession([
        {"error": {"message": "Invalid location parameter", "code": 100}},
        {"id": "c1"}, {"status_code": "FINISHED"}, {"id": "m1"},
    ])
    publisher = InstagramPublisher(SETTINGS, session=session, sleep=lambda s: None)
    assert publisher.publish_image("https://x/img.jpg", "hello", location_id="bad_loc") == "m1"
    assert session.calls[0][2]["location_id"] == "bad_loc"
    assert "location_id" not in session.calls[1][2]

    car_session = FakeSession([
        {"id": "k1"}, {"status_code": "FINISHED"},
        {"id": "k2"}, {"status_code": "FINISHED"},
        {"id": "car"}, {"status_code": "FINISHED"}, {"id": "m2"},
    ])
    car_pub = InstagramPublisher(SETTINGS, session=car_session, sleep=lambda s: None)
    assert car_pub.publish_carousel(["https://x/1.jpg", "https://x/2.jpg"], "hi", location_id="778899") == "m2"
    assert car_session.calls[4][2]["location_id"] == "778899"
