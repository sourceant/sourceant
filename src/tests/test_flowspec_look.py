import re
from pathlib import Path

import pytest

from src.core.flowspec import icon_catalogue
from src.core.flowspec.compiler import compile_spec
from src.core.flowspec.drafting import language_reference
from src.core.flowspec.look import DEFAULT_ICONS, DEFAULT_PLACES

FIXTURES = Path(__file__).parent / "fixtures" / "flowspec"
REFERENCE = (FIXTURES / "look-reference.flow").read_text()
LANGUAGE = language_reference()
COMPILING = [
    path
    for path in sorted(FIXTURES.rglob("*.flow"))
    if compile_spec(path.read_text())["ok"]
]


def documented_look() -> str:
    section = LANGUAGE.split("## 12. Look", 1)[1].split("\n## ", 1)[0]
    return re.search(r"```\n(look\n.*?)```", section, re.S).group(1)


def looks(ir: dict, *, placed_only: bool = False) -> list[dict]:
    """Look warnings; ``placed_only`` drops the ones for actors a test leaves out."""
    return [
        d
        for d in ir["diagnostics"]
        if d["code"].startswith("look-")
        and not (placed_only and d["code"] == "look-unplaced-actor")
    ]


def with_look(*lines: str) -> dict:
    return compile_spec(
        REFERENCE + "\nlook\n" + "".join(f"  {line}\n" for line in lines)
    )


@pytest.mark.parametrize("path", COMPILING, ids=lambda path: path.name)
def test_every_spec_plays_without_a_look(path):
    ir = compile_spec(path.read_text())
    look = ir["look"]

    assert look["written"] is False
    assert looks(ir) == []
    assert set(look["actors"]) == {actor["id"] for actor in ir["actors"]}
    places = {place["id"] for place in look["places"]}
    assert {actor["place"] for actor in look["actors"].values()} == places
    for actor in ir["actors"]:
        assert look["actors"][actor["id"]]["icon"] == DEFAULT_ICONS[actor["type"]]
    named = {actor["icon"] for actor in look["actors"].values()} | {
        place["icon"] for place in look["places"]
    }
    assert named <= set(look["icons"])
    assert all(drawing["body"] for drawing in look["icons"].values())


def test_the_documented_example_compiles_without_a_warning():
    ir = compile_spec(REFERENCE + "\n" + documented_look())

    assert ir["ok"], ir["diagnostics"]
    assert looks(ir) == []
    look = ir["look"]
    assert look["written"] is True
    assert [place["id"] for place in look["places"]] == ["Phone", "Backend", "Outside"]
    assert look["actors"]["WebApp"]["screen"] == "phone"
    assert look["actors"]["Mailer"]["icon"] == "logos:sendgrid-icon"
    assert look["carry"]["RequestReset.send"] == {
        "thing": "Link",
        "label": "Reset your password",
        "leaves": True,
    }
    assert look["tones"]["RequestReset.send.bounced"] == "bad"
    assert look["screens"]["RequestReset.pretend"]["like"] == "RequestReset.confirm"
    shown = {one["path"]: one for one in look["shows"]}
    assert shown["Requests.sent"]["as"] == "pips" and shown["Requests.sent"]["of"] == 3
    assert shown["Account.exists"]["values"] == {"true": "exists", "false": "none"}
    every = {
        name
        for name in re.findall(r"\b([a-z]+:[a-z0-9-]+)", documented_look())
        if name.split(":")[0] in icon_catalogue.LIBRARIES
    }
    assert every <= set(look["icons"])


def test_twins_are_compared_on_the_screen_a_person_sees():
    ir = compile_spec(REFERENCE + "\n" + documented_look())
    (twin,) = ir["look"]["twins"]

    assert twin["same"] is True
    assert twin["screens"][0] == {
        "title": "Check your email",
        "parts": [
            {
                "type": "text",
                "texts": ["If that address has an account, a link is on its way."],
            }
        ],
    }


def test_twins_that_differ_are_a_warning_not_an_error():
    ir = with_look(
        'place Phone device "Phone"',
        "actor WebApp in Phone screen phone",
        'screen RequestReset.confirm "Check your email"',
        'screen RequestReset.pretend "No such account"',
        'twin LinkSent UnknownEmail "Same reply"',
    )

    assert ir["ok"] is True
    assert [d["code"] for d in looks(ir) if d["code"] == "look-twin-differs"] == [
        "look-twin-differs"
    ]
    assert ir["look"]["twins"][0]["same"] is False


def test_twins_with_no_screen_to_compare_say_so():
    ir = with_look('twin LinkSent UnknownEmail "Same reply"')

    assert [d["code"] for d in looks(ir, placed_only=True)] == ["look-twin-unseen"]
    assert ir["look"]["twins"][0]["same"] is False


def test_screen_text_reads_the_state_of_the_moment():
    ir = with_look(
        'place Phone device "Phone"',
        "actor WebApp in Phone screen phone",
        'screen RequestReset.confirm "Sent to {Account.email}" text "{Requests.sent} so far" secret "Code" from Account.sessions',
        'twin LinkSent LinkSent "itself"',
    )

    assert looks(ir, placed_only=True) == []
    screen = ir["look"]["twins"][0]["screens"][0]
    assert screen["title"] == "Sent to ana@example.com"
    assert screen["parts"][0]["texts"] == ["1 so far"]
    assert screen["parts"][1]["value"] == 2


BAD_LINES = [
    ("place Phone device", "look-syntax"),
    ('place Phone window "Phone"', "look-unknown-frame"),
    ("actor Nobody in Phone", "look-unknown-actor"),
    ("actor User in Nowhere", "look-unknown-place"),
    ("actor Auth in Phone icon solar:keys", "look-unknown-icon"),
    ("actor User in Phone screen watch", "look-syntax"),
    (
        'thing Card "Card" icon lucide:credit-card shows Card.number',
        "look-unknown-field",
    ),
    ("carry RequestReset.nowhere Address", "look-unknown-step"),
    ("carry Other.send Address", "look-unknown-flow"),
    ("carry submit Ghost", "look-unknown-thing"),
    ('show Account.email "Email" as pips', "look-syntax"),
    ('word Account.exists maybe "unsure"', "look-unknown-value"),
    ('word Token.status NONE "none"', "look-unknown-show"),
    ("tone RequestReset.Lost bad", "look-unknown-outcome"),
    ("tone RequestReset.send.lost bad", "look-unknown-answer"),
    ("tone RequestReset.Sent great", "look-syntax"),
    ('screen RequestReset.send "Sending"', "look-screen-step"),
    ("screen RequestReset.confirm like RequestReset.ask", "look-unknown-screen"),
    ('screen RequestReset.confirm "Done" secret "Code"', "look-syntax"),
    (
        'screen RequestReset.confirm "Done" progress "Sent" from Requests.sent',
        "look-syntax",
    ),
    ('screen RequestReset.confirm "Hi {Account.name}"', "look-unknown-field"),
    ('screen RequestReset.confirm "Done" dance "now"', "look-syntax"),
    ('twin LinkSent Missing "reply"', "look-unknown-scenario"),
    ('say RequestReset.submit "one" "two"', "look-syntax"),
    ("dance around", "look-syntax"),
]


@pytest.mark.parametrize(
    "bad,code", BAD_LINES, ids=[code + ":" + bad for bad, code in BAD_LINES]
)
def test_a_bad_line_is_a_warning_on_its_line_and_the_rest_still_applies(bad, code):
    good = [
        'place Phone device "Phone"',
        "actor User in Phone icon solar:user-bold-duotone",
        "actor WebApp in Phone screen phone",
        'thing Address "{Account.email}" icon lucide:mail',
        'show Account.exists "Account" as flag',
    ]
    ir = with_look(*good, bad)
    bad_line = REFERENCE.count("\n") + 2 + len(good) + 1

    assert ir["ok"] is True, ir["diagnostics"]
    found = [d for d in looks(ir) if d["code"] != "look-unplaced-actor"]
    assert [(d["code"], d["line"]) for d in found] == [(code, bad_line)]
    assert ir["look"]["actors"]["User"]["icon"] == "solar:user-bold-duotone"
    assert ir["look"]["actors"]["WebApp"]["screen"] == "phone"


def test_an_unknown_icon_suggests_real_ones():
    ir = with_look('place Phone device "Phone"', "actor User in Phone icon solar:keys")
    (warning,) = [d for d in looks(ir) if d["code"] == "look-unknown-icon"]
    suggested = re.findall(r"[a-z]+:[a-z0-9-]+", warning["message"].split(";", 1)[1])

    assert suggested and all(icon_catalogue.resolve(name) for name in suggested)


def test_a_step_two_flows_share_must_name_its_flow():
    source = REFERENCE + (
        '\nflow Again "Ask again"\n  trigger "again"\n  submit: WebApp -> Auth : ask again\n  end Done "done"\n'
        'scenario Twice "again"\n  for Again\n  expect Done\n'
    )
    source = source.replace(
        'scenario LinkSent "A known address asks"\n',
        'scenario LinkSent "A known address asks"\n  for RequestReset\n',
    )
    source = source.replace(
        'scenario UnknownEmail "An unknown address asks"\n',
        'scenario UnknownEmail "An unknown address asks"\n  for RequestReset\n',
    )
    source = source.replace(
        'scenario Bounce "The email bounces"\n',
        'scenario Bounce "The email bounces"\n  for RequestReset\n',
    )
    ambiguous = compile_spec(
        source + '\nlook\n  thing T "T" icon lucide:mail\n  carry submit T\n'
    )
    named = compile_spec(
        source + '\nlook\n  thing T "T" icon lucide:mail\n  carry Again.submit T\n'
    )

    assert ambiguous["ok"] and named["ok"]
    assert [d["code"] for d in looks(ambiguous, placed_only=True)] == [
        "look-ambiguous-step"
    ]
    assert (
        looks(named, placed_only=True) == []
        and "Again.submit" in named["look"]["carry"]
    )


def test_an_actor_left_out_of_a_written_look_is_named_and_still_placed():
    ir = with_look('place Phone device "Phone"', "actor User in Phone")
    unplaced = sorted(
        d["message"] for d in looks(ir) if d["code"] == "look-unplaced-actor"
    )

    assert len(unplaced) == 3
    assert ir["look"]["actors"]["Auth"]["place"].startswith("default-")
    assert ir["look"]["actors"]["User"]["icon"] == DEFAULT_ICONS["person"]


def test_a_look_never_changes_behaviour_requirements_or_runs():
    plain = compile_spec(REFERENCE)
    styled = compile_spec(REFERENCE + "\n" + documented_look())
    restyled = compile_spec(
        REFERENCE
        + "\n# a note\n"
        + documented_look().replace("Acme", "Initech")
        + "\n  # trailing note\n\n"
    )

    assert len({plain["revision"], styled["revision"], restyled["revision"]}) == 3
    assert plain["behaviour"] == styled["behaviour"] == restyled["behaviour"]
    assert plain["requirements"] == styled["requirements"]
    assert plain["runs"] == styled["runs"]
    assert plain["summary"] == styled["summary"]
    changed = compile_spec(
        REFERENCE.replace("request a reset link", "ask for a reset link")
        + "\n"
        + documented_look()
    )
    assert changed["behaviour"] != styled["behaviour"]


def test_comments_and_blank_lines_inside_a_look_do_not_change_behaviour():
    body = documented_look()
    noted = body.replace(
        "\n  place Phone", "\n  # where things sit\n\n  place Phone", 1
    )

    assert (
        compile_spec(REFERENCE + "\n" + noted)["behaviour"]
        == compile_spec(REFERENCE + "\n" + body)["behaviour"]
    )


def test_every_default_icon_exists():
    for name in [
        *DEFAULT_ICONS.values(),
        *(place[3] for place in DEFAULT_PLACES.values()),
    ]:
        assert icon_catalogue.resolve(name), name


def test_icon_search_finds_whole_words_first_and_only_real_names():
    first = icon_catalogue.search("key")[0].split(":")[1].split("-")
    assert [word for word in first if word not in icon_catalogue.STYLE_WORDS] == ["key"]
    assert icon_catalogue.search("user")[0] == "solar:user-bold-duotone"
    assert "logos:stripe" in icon_catalogue.search("stripe")
    assert icon_catalogue.search("postgresql", "logos") == ["logos:postgresql"]
    for name in icon_catalogue.search("credit card"):
        assert icon_catalogue.resolve(name), name
    assert (
        icon_catalogue.search("insurance shield")[0].split(":")[1].startswith("shield")
    )
    both = icon_catalogue.search("credit card")[0]
    assert {"credit", "card"} <= set(both.split(":")[1].split("-"))
    assert icon_catalogue.search("") == []
    assert icon_catalogue.search("zzqqx") == []
    assert icon_catalogue.resolve("solar:no-such-icon") is None
    assert icon_catalogue.resolve("unknown:key") is None
    assert icon_catalogue.resolve("key") is None
