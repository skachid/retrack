"""What leaves this computer (or, hosted, Retrack's server), for a given set of scan settings.

The page copy says "an AI service" rather than naming Claude: users only need
to know that it's an outside AI and exactly what it receives.

data_flows() is the single source of truth. Every privacy sentence in the web
UI is built from it, and tests/test_web.py runs real visits (the free check,
then checkout) with each toggle combination and checks that what is actually
sent at each stage matches it exactly. So if
someone changes what a check sends, that test fails until this file (and so
the copy) is updated too.

Hosted (RETRACK_HOSTED=1, see hosting.py) the file is on Retrack's server, not the
user's computer, so where_words() and KEPT_HOSTED say so; what goes on to The MLC
and the AI service is the same in both modes.
"""

from dataclasses import dataclass

from .hosting import is_hosted

# What each kind of request carries, in the order we list them.
ISRCS, SONG_CODES, TITLES, WRITER_NAMES = "ISRCs", "MLC song codes", "song titles", "writer names"
ORDER = (ISRCS, SONG_CODES, TITLES, WRITER_NAMES)


@dataclass(frozen=True)
class Flows:
    mlc: frozenset          # what the free check sends to The MLC's Public Search API
    claude: frozenset       # what the free check sends to the AI service: always nothing now
    mlc_paid: frozenset     # sent to The MLC after checkout: paid songs, paid add-ons only
    claude_paid: frozenset  # sent to the AI service after checkout: paid songs, paid add-ons only

    @property
    def mlc_all(self):
        return self.mlc | self.mlc_paid

    @property
    def claude_all(self):
        return self.claude | self.claude_paid


def data_flows(smart_names=False, ai_search=False, mock=False):
    """What a visit with these settings sends, to whom, and when.

    - The free check: ISRCs (POST /search/recordings) and MLC song codes (POST /works)
      to The MLC. Nothing to the AI service, whatever the settings.
    - After checkout, for the paid songs only, and only for the add-ons bought
      (smart_names / ai_search here mean "this paid add-on is in the order"):
        AI search (red songs): song titles and writer names to The MLC's song search
        (POST /search/songcode), and to Claude (variants, then "same song?").
        Smart names (songs with a missing writer): pairs of writer names to Claude.
    - Sample data mode (--mock): nothing leaves the computer at all.
    """
    if mock:
        return Flows(frozenset(), frozenset(), frozenset(), frozenset())
    mlc_paid, claude_paid = set(), set()
    if ai_search:
        mlc_paid |= {TITLES, WRITER_NAMES}
        claude_paid |= {TITLES, WRITER_NAMES}
    if smart_names:
        claude_paid |= {WRITER_NAMES}
    return Flows(frozenset({ISRCS, SONG_CODES}), frozenset(), frozenset(mlc_paid), frozenset(claude_paid))


def _listed(kinds):
    names = [k for k in ORDER if k in kinds]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


KEPT = ("Kept on this computer, then deleted.",
        "Your file sits in a private folder on this computer while you work. It’s deleted when you "
        "press Delete my files now, or when Retrack stops.")
KEPT_HOSTED = ("Kept on Retrack’s server, then deleted within 60 minutes.",
               "Your file is uploaded to Retrack’s server, not kept on your computer. It sits in a private "
               "folder there while you work and is deleted within 60 minutes, or sooner when you press "
               "Delete my files now.")


def _hosted(hosted):
    return is_hosted() if hosted is None else hosted


def where_words(hosted=None):
    """Where the user's file is: "this computer" locally, "Retrack’s server" hosted."""
    return "Retrack’s server" if _hosted(hosted) else "this computer"


def leaves_heading(tense, hosted=None):
    """The heading over the privacy list: tense is "will", "is" or "did".
    Locally the file is on this computer, so the question is what leaves it. Hosted it's
    already on Retrack's server, so the question is what Retrack passes on from there."""
    if _hosted(hosted):
        return {"will": "What Retrack will pass on", "is": "What Retrack is passing on",
                "did": "What Retrack passed on"}[tense]
    return {"will": "What will leave this computer", "is": "What is leaving this computer",
            "did": "What left this computer"}[tense]
NO_AUDIO = ("No audio, no training.",
            "Retrack never touches your recordings and never learns from your catalog.")


def privacy_items(smart_names=False, ai_search=False, mock=False, hosted=None):
    """(heading, sentence) pairs describing exactly what these settings send.
    hosted=None: whatever RETRACK_HOSTED says."""
    flows = data_flows(smart_names, ai_search, mock)
    if mock:
        mlc = ("Nothing goes to The MLC.", "Sample data mode: every answer comes from Retrack’s "
                                           "built-in test data.")
        claude = ("Nothing goes to an AI service.", "Sample data mode uses offline stand-ins for the "
                                                    "extra checks.")
    else:
        mlc_sentence = "Only those, through its Public Search API. Never the whole file."
        if flows.mlc_paid:
            mlc_sentence += (f" After checkout, the AI search add-on also sends it the "
                             f"{_listed(flows.mlc_paid)} of the songs you pay for.")
        mlc = (f"To The MLC: {_listed(flows.mlc)}.", mlc_sentence)
        if flows.claude_paid:
            claude = (f"To an AI service, after checkout: {_listed(flows.claude_paid)}.",
                      "Only for the songs you pay for, and only for the add-ons you buy. The free "
                      "check sends nothing there. ISRCs, audio and money figures never go there.")
        else:
            claude = ("Nothing goes to an AI service.", "No add-ons are chosen.")
    return [KEPT_HOSTED if _hosted(hosted) else KEPT, mlc, claude, NO_AUDIO]


def privacy_text(smart_names=False, ai_search=False, mock=False, hosted=None):
    """The same, as one string (for tests and plain-text use)."""
    return " ".join(f"{h} {s}" for h, s in privacy_items(smart_names, ai_search, mock, hosted))
