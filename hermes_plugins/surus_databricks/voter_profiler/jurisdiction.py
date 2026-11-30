"""The place a run is about.

The pipeline was written for Milwaukee County, WI: the search queries, the .gov
and news sites it trusts, the FEC city, the voter-file state and the report text
were all fixed there. Mercury runs it for any county in Illinois, Wisconsin or
Michigan, so every place-specific value now comes from here, set once per run
with configure().
"""
import re

STATE_NAMES = {"IL": "Illinois", "WI": "Wisconsin", "MI": "Michigan"}

# Whether the state registers voters by party. Wisconsin and Michigan do not, so a
# party code in their voter file is modeled, not observed.
PARTY_REGISTRATION = {"IL": False, "WI": False, "MI": False}

# Statewide outlets whose pages count as news evidence, plus local lists for the
# counties that have one. Milwaukee's list is the original pipeline's.
STATE_NEWS = {
    "WI": ("jsonline.com", "wpr.org", "wisn.com", "wisconsinexaminer.com", "madison.com",
           "wispolitics.com", "channel3000.com"),
    "IL": ("chicagotribune.com", "suntimes.com", "capitolnewsillinois.com", "wbez.org",
           "dailyherald.com", "nprillinois.org", "stltoday.com"),
    "MI": ("freep.com", "detroitnews.com", "mlive.com", "michiganradio.org", "bridgemi.com",
           "michiganadvance.com"),
}
COUNTY_NEWS = {
    ("WI", "MILWAUKEE"): ("jsonline.com", "urbanmilwaukee.com", "wpr.org", "tmj4.com", "wisn.com",
                          "fox6now.com", "cbs58.com", "milwaukeemag.com", "biztimes.com", "wuwm.com"),
}

_state = "WI"
_county = "Milwaukee"


def configure(state, county=None):
    """Set the run's place: a state code (IL, WI or MI) and optionally a county."""
    global _state, _county
    code = (state or "").strip().upper()
    if code not in STATE_NAMES:
        by_name = {v.upper(): k for k, v in STATE_NAMES.items()}
        code = by_name.get(code, "")
    if not code:
        raise ValueError(f"state must be IL, WI or MI, not {state!r}")
    _state = code
    _county = re.sub(r"\s+county$", "", (county or "").strip(), flags=re.I).strip().title() or None


def state():
    return _state


def state_name():
    return STATE_NAMES[_state]


def county():
    return _county


def county_slug():
    return re.sub(r"[^a-z]", "", (_county or "").lower())


def place():
    """How the place is written in a search: '"Cook County"' or '"Illinois"'."""
    return f'"{_county} County"' if _county else f'"{state_name()}"'


def place_words():
    """Plain words for free-text queries: 'Cook County' or 'Illinois'."""
    return f"{_county} County" if _county else state_name()


def place_label():
    return f"{_county} County, {_state}" if _county else state_name()


def context_word():
    """A word a page about this place should contain (used to reject namesakes)."""
    return (_county or state_name()).lower()


def gov_hints():
    hints = [".gov"]
    slug = county_slug()
    if slug:
        hints += [f"{slug}county", f"county.{slug}", f"co.{slug}."]
    return tuple(hints)


def news_hints():
    local = COUNTY_NEWS.get((_state, (_county or "").upper()), ())
    return tuple(dict.fromkeys(local + STATE_NEWS.get(_state, ())))


def stop_words():
    words = {"county", "city", state_name().lower()}
    words.update(w for w in re.findall(r"[a-z]+", (_county or "").lower()))
    return words


def voter_file_note():
    """Why the voter file's party fields are excluded, for this state."""
    if PARTY_REGISTRATION.get(_state):
        return "the voter file's party code"
    return (f"the voter-file party code, ideology scores and voter segmentation "
            f"({state_name()} has no party registration, so those are modeled values, not observations)")
