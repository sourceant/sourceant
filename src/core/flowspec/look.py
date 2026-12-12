"""The look block: how a spec is staged when it plays.

A look never changes behaviour. Every problem in it is a warning on its line,
the line is left out, and the spec still compiles, runs and can be approved.
The compiled look is complete: actors without a place get one from their type,
and every icon it names is embedded, so a player needs nothing else.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import icon_catalogue
from .parser import Diagnostic, Line, Spec

FRAMES = ("device", "browser", "terminal", "room", "cloud", "plain")
SCREENS = ("phone", "tablet", "browser", "terminal")
TONES = ("good", "warn", "bad", "neutral")
SHOW_AS = ("value", "count", "pips", "items", "flag")
PARTS = {
    # part: (fewest, most) quoted texts
    "title": (1, 1),
    "text": (1, 1),
    "note": (1, 1),
    "error": (1, 1),
    "button": (1, 1),
    "link": (1, 1),
    "line": (1, 1),
    "field": (1, 2),
    "secret": (1, 1),
    "message": (2, 3),
    "item": (1, 1),
    "progress": (1, 1),
}
READS_FIELD = {"secret", "progress"}

DEFAULT_PLACES = {
    # Ids carry a hyphen, which no author's id can, so they never collide.
    "person": (
        "default-people",
        "device",
        "People",
        "solar:users-group-rounded-bold-duotone",
    ),
    "ui": (
        "default-people",
        "device",
        "People",
        "solar:users-group-rounded-bold-duotone",
    ),
    "service": ("default-ours", "room", "Our system", "solar:server-2-bold-duotone"),
    "external": ("default-outside", "cloud", "Outside", "solar:global-bold-duotone"),
}
DEFAULT_ICONS = {
    "person": "solar:user-bold-duotone",
    "ui": "solar:monitor-bold-duotone",
    "service": "solar:server-2-bold-duotone",
    "external": "solar:global-bold-duotone",
}
DEFAULT_SCREEN = {"ui": "browser"}

_TOKEN = re.compile(r'"([^"]*)"|(\S+)')
_PATH = re.compile(r"^([A-Za-z_]\w*)\.([A-Za-z_]\w*)$")
_TEMPLATE = re.compile(r"\{([A-Za-z_]\w*\.[A-Za-z_]\w*)\}")


@dataclass
class Token:
    word: str | None = None
    text: str | None = None

    @property
    def value(self) -> str | None:
        return self.word if self.word is not None else self.text


def _tokens(text: str) -> list[Token]:
    return [
        (
            Token(text=match.group(1))
            if match.group(1) is not None
            else Token(word=match.group(2))
        )
        for match in _TOKEN.finditer(text)
    ]


def look_lines(lines: list[Line]) -> set[int]:
    """Line numbers inside look blocks, comments and blank lines included."""
    numbers: set[int] = set()

    def last(line: Line) -> int:
        return max([line.number] + [last(child) for child in line.children])

    for line in lines:
        numbers.update(range(line.number, last(line) + 1))
    return numbers


class _Skip(Exception):
    pass


class LookBuilder:
    def __init__(
        self,
        spec: Spec,
        blocks: list[Line],
        runs: list[dict],
        diagnostics: list[Diagnostic],
    ):
        self.spec = spec
        self.blocks = blocks
        self.runs = runs
        self.diagnostics = diagnostics
        self.icons: dict[str, dict] = {}
        self.look: dict = {
            "written": bool(blocks),
            "brand": None,
            "places": [],
            "actors": {},
            "things": {},
            "carry": {},
            "shows": [],
            "tones": {},
            "screens": {},
            "say": {},
            "twins": [],
        }
        self.seen: set[tuple[str, str]] = set()
        self.fields = {
            f"{entity.id}.{name}": spec_field
            for entity in spec.entities.values()
            for name, spec_field in entity.fields.items()
        }
        self.steps: dict[str, list[str]] = {}
        for flow in spec.flows.values():
            for name in flow.steps:
                self.steps.setdefault(name, []).append(flow.id)

    def warn(self, code: str, message: str, line: int):
        self.diagnostics.append(Diagnostic("warning", f"look-{code}", message, line))
        raise _Skip

    def once(self, what: str, key: str, line: int):
        if (what, key) in self.seen:
            self.warn(
                "duplicate", f"The look already says how to show {what} '{key}'", line
            )
        self.seen.add((what, key))

    def icon(self, name: str | None, line: int) -> str | None:
        if name is None:
            return None
        if icon_catalogue.resolve(name) is None:
            suggestions = icon_catalogue.closest(name)
            hint = (
                f"; try {', '.join(suggestions)}"
                if suggestions
                else "; find_icons lists names"
            )
            self.warn("unknown-icon", f"No icon '{name}'{hint}", line)
        self.icons[name] = icon_catalogue.resolve(name)
        return name

    def step(self, name: str, line: int) -> str:
        """``Flow.step``, from either that or a step name used by one flow."""
        if "." in name:
            flow, _, step = name.partition(".")
            if flow not in self.spec.flows:
                self.warn("unknown-flow", f"Unknown flow '{flow}'", line)
            if step not in self.spec.flows[flow].steps:
                self.warn("unknown-step", f"Flow '{flow}' has no step '{step}'", line)
            return name
        flows = self.steps.get(name, [])
        if not flows:
            self.warn("unknown-step", f"No flow has a step '{name}'", line)
        if len(flows) > 1:
            self.warn(
                "ambiguous-step",
                f"Step '{name}' is in {', '.join(flows)}; write it as Flow.{name}",
                line,
            )
        return f"{flows[0]}.{name}"

    def path(self, name: str, line: int) -> str:
        if name not in self.fields:
            self.warn("unknown-field", f"Unknown field '{name}'", line)
        return name

    def texts(self, *values: str | None, line: int):
        for value in values:
            for path in _TEMPLATE.findall(value or ""):
                self.path(path, line)

    def build(self) -> dict:
        for block in self.blocks:
            for line in block.children:
                if line.children:
                    self.diagnostics.append(
                        Diagnostic(
                            "warning",
                            "look-syntax",
                            "Look lines take no indented lines",
                            line.children[0].number,
                        )
                    )
                tokens = _tokens(line.text)
                handler = (
                    getattr(self, f"line_{tokens[0].word}", None)
                    if tokens[0].word
                    else None
                )
                try:
                    if handler is None:
                        self.warn(
                            "syntax",
                            f"A look line starts with one of {', '.join(sorted(self._keywords()))}",
                            line.number,
                        )
                    handler(tokens[1:], line.number)
                except _Skip:
                    continue
        self.defaults()
        self.check_twins()
        self.look["icons"] = {
            name: drawing for name, drawing in sorted(self.icons.items()) if drawing
        }
        return self.look

    @classmethod
    def _keywords(cls) -> set[str]:
        return {name[5:] for name in dir(cls) if name.startswith("line_")}

    def _options(
        self, tokens: list[Token], line: int, allowed: dict[str, int]
    ) -> tuple[list[Token], dict[str, list[Token]]]:
        """Split leading positional tokens from ``keyword value`` options."""
        positional: list[Token] = []
        options: dict[str, list[Token]] = {}
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token.word in allowed:
                count = allowed[token.word]
                values = tokens[index + 1 : index + 1 + count]
                if len(values) < count:
                    self.warn(
                        "syntax",
                        f"'{token.word}' needs {count} value{'s' if count > 1 else ''}",
                        line,
                    )
                options[token.word] = values
                index += 1 + count
            elif options:
                self.warn("syntax", f"Cannot read '{token.value}' here", line)
            else:
                positional.append(token)
                index += 1
        return positional, options

    def line_brand(self, tokens: list[Token], line: int):
        positional, options = self._options(tokens, line, {"icon": 1})
        if len(positional) != 1 or positional[0].text is None:
            self.warn("syntax", 'Write brand "Name" [icon library:name]', line)
        self.once("brand", "brand", line)
        icon = self.icon(options["icon"][0].value, line) if "icon" in options else None
        self.look["brand"] = {"name": positional[0].text, "icon": icon}

    def line_place(self, tokens: list[Token], line: int):
        positional, options = self._options(tokens, line, {"icon": 1})
        if (
            len(positional) != 3
            or positional[0].word is None
            or positional[2].text is None
        ):
            self.warn("syntax", 'Write place Id frame "Name" [icon library:name]', line)
        place, frame, name = positional[0].word, positional[1].word, positional[2].text
        if frame not in FRAMES:
            self.warn(
                "unknown-frame", f"A place's frame is one of {', '.join(FRAMES)}", line
            )
        self.once("place", place, line)
        icon = self.icon(options["icon"][0].value, line) if "icon" in options else None
        self.look["places"].append(
            {"id": place, "frame": frame, "name": name, "icon": icon}
        )

    def line_actor(self, tokens: list[Token], line: int):
        positional, options = self._options(
            tokens, line, {"in": 1, "icon": 1, "screen": 1, "caption": 1}
        )
        if len(positional) != 1 or positional[0].word is None or "in" not in options:
            self.warn(
                "syntax",
                "Write actor Id in Place [icon library:name] [screen phone|browser|terminal]",
                line,
            )
        actor = positional[0].word
        if actor not in self.spec.actors:
            self.warn("unknown-actor", f"Unknown actor '{actor}'", line)
        place = options["in"][0].value
        if place not in {one["id"] for one in self.look["places"]}:
            self.warn(
                "unknown-place",
                f"Unknown place '{place}'; declare places before actors",
                line,
            )
        screen = options["screen"][0].value if "screen" in options else None
        if screen is not None and screen not in SCREENS:
            self.warn("syntax", f"A screen is one of {', '.join(SCREENS)}", line)
        self.once("actor", actor, line)
        self.look["actors"][actor] = {
            "place": place,
            "icon": (
                self.icon(options["icon"][0].value, line) if "icon" in options else None
            ),
            "screen": screen,
            "caption": options["caption"][0].text if "caption" in options else None,
        }

    def line_thing(self, tokens: list[Token], line: int):
        positional, options = self._options(tokens, line, {"icon": 1, "shows": 1})
        if (
            len(positional) != 2
            or positional[0].word is None
            or positional[1].text is None
            or "icon" not in options
        ):
            self.warn(
                "syntax",
                'Write thing Id "Label" icon library:name [shows Entity.field]',
                line,
            )
        thing = positional[0].word
        self.once("thing", thing, line)
        shows = (
            self.path(options["shows"][0].value, line) if "shows" in options else None
        )
        self.look["things"][thing] = {
            "label": positional[1].text,
            "icon": self.icon(options["icon"][0].value, line),
            "shows": shows,
        }

    def line_carry(self, tokens: list[Token], line: int):
        positional, options = self._options(tokens, line, {"label": 1, "leaves": 0})
        if len(positional) != 2:
            self.warn(
                "syntax", 'Write carry Flow.step Thing [label "text"] [leaves]', line
            )
        step = self.step(positional[0].value, line)
        thing = positional[1].value
        if thing not in self.look["things"]:
            self.warn(
                "unknown-thing",
                f"Unknown thing '{thing}'; declare things before carrying them",
                line,
            )
        label = options["label"][0].text if "label" in options else None
        self.texts(label, line=line)
        self.once("carry", step, line)
        self.look["carry"][step] = {
            "thing": thing,
            "label": label,
            "leaves": "leaves" in options,
        }

    def line_show(self, tokens: list[Token], line: int):
        positional, options = self._options(
            tokens, line, {"icon": 1, "of": 1, "unit": 1, "as": 1}
        )
        if len(positional) != 2 or positional[1].text is None:
            self.warn(
                "syntax",
                'Write show Entity.field "Label" [icon …] [as value|count|pips|items|flag] [of N] [unit "u"]',
                line,
            )
        path = self.path(positional[0].value, line)
        style = options["as"][0].value if "as" in options else "value"
        if style not in SHOW_AS:
            self.warn("syntax", f"'as' is one of {', '.join(SHOW_AS)}", line)
        maximum = None
        if "of" in options:
            raw = options["of"][0].value or ""
            if not raw.isdigit():
                self.warn("syntax", "'of' takes a whole number", line)
            maximum = int(raw)
        if style == "pips" and maximum is None:
            self.warn("syntax", "Pips need 'of N'", line)
        self.once("show", path, line)
        self.look["shows"].append(
            {
                "path": path,
                "label": positional[1].text,
                "icon": (
                    self.icon(options["icon"][0].value, line)
                    if "icon" in options
                    else None
                ),
                "as": style,
                "of": maximum,
                "unit": options["unit"][0].text if "unit" in options else None,
                "values": {},
            }
        )

    def line_word(self, tokens: list[Token], line: int):
        """word Entity.field VALUE "text": how one value of a field reads."""
        if len(tokens) != 3 or tokens[2].text is None:
            self.warn("syntax", 'Write word Entity.field VALUE "how it reads"', line)
        path = self.path(tokens[0].value, line)
        shown = next((one for one in self.look["shows"] if one["path"] == path), None)
        if shown is None:
            self.warn("unknown-show", f"Show '{path}' before naming its words", line)
        spec_field = self.fields[path]
        value = tokens[1].value
        allowed = spec_field.values or (
            ["true", "false"] if spec_field.type == "bool" else None
        )
        if allowed is not None and value not in allowed:
            self.warn("unknown-value", f"'{value}' is not a value of '{path}'", line)
        shown["values"][value] = tokens[2].text

    def line_tone(self, tokens: list[Token], line: int):
        if len(tokens) != 2 or tokens[1].word not in TONES:
            self.warn(
                "syntax",
                f"Write tone Flow.Outcome {'|'.join(TONES)}, or tone Flow.step.answer …",
                line,
            )
        target = tokens[0].value or ""
        parts = target.split(".")
        if len(parts) == 2:
            flow, outcome = parts
            if (
                flow not in self.spec.flows
                or outcome not in self.spec.flows[flow].outcomes
            ):
                self.warn("unknown-outcome", f"Unknown outcome '{target}'", line)
        elif len(parts) == 3:
            step = self.step(".".join(parts[:2]), line)
            flow, name = step.split(".")
            if parts[2] not in self.spec.flows[flow].steps[name].answers:
                self.warn(
                    "unknown-answer", f"Step '{step}' cannot answer '{parts[2]}'", line
                )
        else:
            self.warn("syntax", "A tone is for Flow.Outcome or Flow.step.answer", line)
        self.once("tone", target, line)
        self.look["tones"][target] = tokens[1].word

    def line_say(self, tokens: list[Token], line: int):
        if len(tokens) != 2 or tokens[1].text is None:
            self.warn("syntax", 'Write say Flow.step "what to say"', line)
        step = self.step(tokens[0].value, line)
        self.texts(tokens[1].text, line=line)
        self.once("say", step, line)
        self.look["say"][step] = tokens[1].text

    def line_screen(self, tokens: list[Token], line: int):
        if not tokens:
            self.warn(
                "syntax",
                'Write screen Flow.step "Title" parts, or screen Flow.start …',
                line,
            )
        target = tokens[0].value or ""
        flow, _, rest = target.partition(".")
        if rest == "start":
            if flow not in self.spec.flows:
                self.warn("unknown-flow", f"Unknown flow '{flow}'", line)
            key = target
        else:
            key = self.step(target, line)
            flow, name = key.split(".")
            step = self.spec.flows[flow].steps[name]
            screens = {
                actor for actor, look in self.look["actors"].items() if look["screen"]
            } or {actor.id for actor in self.spec.actors.values() if actor.type == "ui"}
            if not {step.source, step.target} & screens:
                self.warn(
                    "screen-step",
                    f"Step '{key}' goes from {step.source} to {step.target}; neither shows a screen",
                    line,
                )
        self.once("screen", key, line)
        rest_tokens = tokens[1:]
        if rest_tokens and rest_tokens[0].word == "like":
            if len(rest_tokens) != 2:
                self.warn("syntax", "Write screen Flow.step like Flow.other", line)
            other = rest_tokens[1].value or ""
            other = other if other.endswith(".start") else self.step(other, line)
            if other not in self.look["screens"]:
                self.warn(
                    "unknown-screen", f"Screen '{other}' is not declared above", line
                )
            self.look["screens"][key] = {**self.look["screens"][other], "like": other}
            return
        if not rest_tokens or rest_tokens[0].text is None:
            self.warn("syntax", "A screen starts with its title in quotes", line)
        screen = {"title": rest_tokens[0].text, "parts": []}
        self.texts(screen["title"], line=line)
        index = 1
        word = lambda at: (
            rest_tokens[at].word if at < len(rest_tokens) else None
        )  # noqa: E731
        while index < len(rest_tokens):
            part_type = rest_tokens[index].word
            if part_type not in PARTS:
                self.warn("syntax", f"Screen parts are {', '.join(PARTS)}", line)
            part: dict = {"type": part_type}
            index += 1
            if part_type == "item" and word(index) == "icon":
                part["icon"] = self.icon(
                    (
                        rest_tokens[index + 1].value
                        if index + 1 < len(rest_tokens)
                        else None
                    ),
                    line,
                )
                index += 2
            fewest, most = PARTS[part_type]
            texts = []
            while (
                index < len(rest_tokens)
                and rest_tokens[index].text is not None
                and len(texts) < most
            ):
                texts.append(rest_tokens[index].text)
                index += 1
            if len(texts) < fewest:
                self.warn(
                    "syntax",
                    f"'{part_type}' takes at least {fewest} quoted text{'s' if fewest > 1 else ''}",
                    line,
                )
            part["texts"] = texts
            self.texts(*texts, line=line)
            if word(index) == "from":
                if part_type not in READS_FIELD | {"field"}:
                    self.warn("syntax", f"'{part_type}' does not read a field", line)
                if index + 1 >= len(rest_tokens):
                    self.warn("syntax", "'from' takes Entity.field", line)
                part["from"] = self.path(rest_tokens[index + 1].value, line)
                index += 2
            if part_type in READS_FIELD and "from" not in part:
                self.warn(
                    "syntax",
                    f"'{part_type}' reads a field: {part_type} \"Label\" from Entity.field",
                    line,
                )
            if part_type == "progress":
                if (
                    word(index) != "of"
                    or index + 1 >= len(rest_tokens)
                    or not (rest_tokens[index + 1].value or "").isdigit()
                ):
                    self.warn(
                        "syntax", 'Write progress "Label" from Entity.field of N', line
                    )
                part["of"] = int(rest_tokens[index + 1].value)
                index += 2
            screen["parts"].append(part)
        self.look["screens"][key] = screen

    def line_twin(self, tokens: list[Token], line: int):
        names = [one.word for one in tokens if one.word]
        captions = [one.text for one in tokens if one.text is not None]
        if len(names) < 2 or len(captions) != 1:
            self.warn(
                "syntax", 'Write twin Scenario Scenario … "what they share"', line
            )
        for name in names:
            if name not in self.spec.scenarios:
                self.warn("unknown-scenario", f"Unknown scenario '{name}'", line)
        self.look["twins"].append(
            {"scenarios": names, "caption": captions[0], "line": line}
        )

    def defaults(self):
        """Give every actor the look of its type where the author gave none."""
        look = self.look
        places = {one["id"] for one in look["places"]}
        for actor in self.spec.actors.values():
            chosen = look["actors"].get(actor.id)
            if chosen is not None:
                if chosen["icon"] is None:
                    chosen["icon"] = self._default_icon(actor.type)
                continue
            if look["written"]:
                self.diagnostics.append(
                    Diagnostic(
                        "warning",
                        "look-unplaced-actor",
                        f"Actor '{actor.id}' has no place in the look",
                        actor.line,
                    )
                )
            place_id, frame, name, icon = DEFAULT_PLACES[actor.type]
            if place_id not in places:
                look["places"].append(
                    {
                        "id": place_id,
                        "frame": frame,
                        "name": name,
                        "icon": icon,
                        "default": True,
                    }
                )
                places.add(place_id)
                self.icons[icon] = icon_catalogue.resolve(icon)
            look["actors"][actor.id] = {
                "place": place_id,
                "icon": self._default_icon(actor.type),
                "screen": DEFAULT_SCREEN.get(actor.type),
                "caption": None,
                "default": True,
            }
        used = {actor["place"] for actor in look["actors"].values()}
        look["places"] = [one for one in look["places"] if one["id"] in used]

    def _default_icon(self, actor_type: str) -> str:
        icon = DEFAULT_ICONS[actor_type]
        self.icons[icon] = icon_catalogue.resolve(icon)
        return icon

    def check_twins(self):
        """Twins promise the person sees the same last screen; check it."""
        runs = {run["scenario"]: run for run in self.runs}
        for twin in self.look["twins"]:
            finals = []
            for name in twin["scenarios"]:
                run = runs.get(name)
                if run is None:
                    finals = []
                    break
                finals.append(self.final_screen(run))
            flows = {runs[name]["flow"] for name in twin["scenarios"] if name in runs}
            twin["screens"] = finals
            if finals and all(one is None for one in finals):
                twin["same"] = False
                self.diagnostics.append(
                    Diagnostic(
                        "warning",
                        "look-twin-unseen",
                        f"{', '.join(twin['scenarios'])} pass no step with a screen, so there is nothing to compare",
                        twin["line"],
                    )
                )
                continue
            twin["same"] = (
                bool(finals)
                and len(flows) == 1
                and all(one == finals[0] for one in finals)
            )
            if finals and not twin["same"]:
                self.diagnostics.append(
                    Diagnostic(
                        "warning",
                        "look-twin-differs",
                        f"{', '.join(twin['scenarios'])} do not end on the same screen",
                        twin["line"],
                    )
                )

    def final_screen(self, run: dict) -> dict | None:
        screen, state = self.look["screens"].get(f"{run['flow']}.start"), run.get(
            "start", {}
        )
        for event in run["trace"]:
            if event.get("type") != "step":
                continue
            found = self.look["screens"].get(f"{run['flow']}.{event['step']}")
            if found is not None:
                screen, state = found, event.get("state", state)
        return render_screen(screen, state) if screen else None


def _value(state: dict, path: str):
    entity, _, name = path.partition(".")
    return state.get(entity, {}).get(name)


def fill(text: str | None, state: dict) -> str | None:
    if text is None:
        return None
    return _TEMPLATE.sub(lambda match: str(_value(state, match.group(1))), text)


def render_screen(screen: dict, state: dict) -> dict:
    """A screen with its templates filled from one state, as a person sees it."""
    parts = []
    for part in screen["parts"]:
        shown = {
            "type": part["type"],
            "texts": [fill(text, state) for text in part["texts"]],
        }
        if "from" in part:
            shown["value"] = _value(state, part["from"])
        if "of" in part:
            shown["of"] = part["of"]
        if "icon" in part:
            shown["icon"] = part["icon"]
        parts.append(shown)
    return {"title": fill(screen["title"], state), "parts": parts}


def build_look(
    spec: Spec, blocks: list[Line], runs: list[dict], diagnostics: list[Diagnostic]
) -> dict:
    return LookBuilder(spec, blocks, runs, diagnostics).build()
