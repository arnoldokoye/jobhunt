import pytest

from jobhunt.profile import EXAMPLE_PROFILE, load_profile, validate_profile


def test_packaged_example():
    identity = load_profile(EXAMPLE_PROFILE)["identity"]
    assert identity["name"] == "Jordan Rivera"
    assert identity["email"] == "jordan.rivera@example.com"


@pytest.mark.parametrize(
    ("profile", "error"),
    [
        ([], "profile: expected object"),
        ({"identity": {"email": "not-an-email"}}, "profile.identity.email"),
        ({"identity": {"name": " "}}, "expected nonempty text"),
        ({"education": {"end": "2028-13"}}, "expected YYYY"),
        ({"education": {"end": "2028-02-30"}}, "expected YYYY"),
        ({"education": {"gpa": 4.1}}, "profile.education.gpa"),
        ({"work_authorization": {"authorized": "yes"}}, "expected boolean"),
        ({"never_fill": [3]}, "profile.never_fill[0]"),
        ({"never_fill": ["["]}, "invalid regular expression"),
        ({"llm_review": "unknown"}, "expected claude, codex, or null"),
        ({"preferences": {"locations": [42]}}, "profile.preferences.locations[0]"),
        ({"identity": {"password": "a-value"}}, "unknown property"),
    ],
)
def test_profile_errors(profile, error):
    with pytest.raises(ValueError) as caught:
        validate_profile(profile)
    assert error in str(caught.value)


def test_bad_yaml_error_does_not_echo_contents(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("identity: [private value\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid profile YAML at line") as caught:
        load_profile(path)
    assert "private value" not in str(caught.value)


def test_unquoted_iso_date_is_preserved(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("education:\n  end: 2028-05-31\n", encoding="utf-8")
    assert load_profile(path)["education"]["end"] == "2028-05-31"
