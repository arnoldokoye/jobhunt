import pytest

from jobhunt.profile import EXAMPLE_PROFILE, load_profile, validate_profile


def test_packaged_example_leaves_personal_and_preference_facts_blank():
    profile = load_profile(EXAMPLE_PROFILE)
    assert profile["identity"] == profile["education"] == profile["work_authorization"] == {}
    assert not any(profile["preferences"].values())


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
        ({"work_authorization": {"US": {"authorized": "yes"}}}, "profile.work_authorization.US.authorized"),
        ({"work_authorization": {"North America": {"authorized": True}}}, "unknown property"),
        ({"standing_answers": {"worked_here_before": {"Globex": "no"}}}, "worked_here_before.Globex"),
        ({"standing_answers": {"checkboxes": {"Globex": {"checkbox-id": "yes"}}}}, "checkboxes.Globex.checkbox-id"),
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


def test_profile_loads_scoped_facts_and_legacy_profiles(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text(
        """
education:
  degree_in_progress: Bachelor's
  highest_degree_earned: High School
work_authorization:
  US: {authorized: true, needs_sponsorship: false}
  NO: {authorized: false}
standing_answers:
  worked_here_before: {Globex: true}
  never_worked_at_any_listed_employer: false
  salary_text: USD 90,000 per year
  checkboxes: {Globex: {checkbox-id: false}}
preferences: {role_families: [Software Engineering], levels: [intern]}
""",
        encoding="utf-8",
    )
    profile = load_profile(path)
    assert profile["work_authorization"]["NO"] == {"authorized": False}
    assert profile["standing_answers"]["worked_here_before"] == {"Globex": True}
    assert profile["standing_answers"]["salary_text"] == "USD 90,000 per year"
    legacy = {"work_authorization": {"authorized": True}, "standing_answers": {"worked_here_before": False}}
    assert validate_profile(legacy) == legacy


def test_profile_loading_moves_standalone_level_keywords(tmp_path):
    path = tmp_path / "profile.yaml"
    content = (
        "preferences:\n"
        "  title_keywords: [Software Engineer Intern, internship, CO-OP, coop, new grad, entry level, junior, experienced]\n"
        "  levels: [intern]\n"
    )
    path.write_text(content, encoding="utf-8")
    assert load_profile(path)["preferences"] == {
        "title_keywords": ["Software Engineer Intern"],
        "levels": ["intern", "co-op", "new grad", "experienced"],
    }
    assert path.read_text(encoding="utf-8") == content
